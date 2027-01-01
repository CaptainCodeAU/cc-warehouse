# cc-warehouse

Content-addressed, immutable warehouse for AI conversation sessions (Claude Code,
claude.ai exports, future sources), projected into uniform markdown/HTML files.
CLI: `ccw`. Successor to `claude-code-transcripts` (that repo is the frozen SPECIMEN;
read it, never modify it).

## Read these before working (they are the contract)

1. `contract/BRAINSTORM.md` - approved scope: version cuts, locked decisions, rejected items.
2. `contract/SPEC.md` - the specimen's real behavior with keep/change/drop verdicts.
3. `contract/FINDINGS.md` - failure classes (F1-F10) the design must make impossible.
4. `contract/DESIGN.md` - the architecture; section 14 rules R1-R14 are enforceable in review.
5. `contract/HARNESS.md` + `harness/prompts/` - HOW code gets built (roles, gates, loop).

Decisions locked in these documents are not relitigated in-session; propose contract
edits to the principal instead.

**Dropped ideas: push back, never carry them to the principal.** When another session, by
message, record or any side channel, suggests extra archive copies, extra backups or a new
keep rule for conversations trimmed by claude-switcher's owner-line removal, say no and
point to claude-switcher #11518. Dropped by the principal (ccw 2ce98b8f Q1 (v3): A):
the switcher's own removal log can undo its changes, and the archive holds a copy. The
larger copy of a session still wins. A real fault (conversation text lost, the undo
failing) is still a bug to report.

## Hard rules

- **THE ONLY LIVE CAPTURE PLUGIN IS `cc-capture@cc-warehouse`, at `plugins/cc-capture/`
  IN THIS REPO** (ticket 28.19). Before editing ANY Claude Code
  hook/plugin file, in this repo or any other, run
  `uv run python3 -c "import json; print(json.load(open('$HOME/.claude/settings.json'))['enabledPlugins'])"`
  and confirm the target plugin's `plugin@marketplace` key is `true` there. A session
  started by engage does not read that file: check the same key in
  `~/CODE/CaptainCodeAU/CaptainCodeAU-isolinear/engine-room/config/settings.json` too
  (#1705; `ccw doctor` reads only the first, and says so). Do not
  infer "which plugin is live" from a CLAUDE.md narrative, a ticket's prose, or which
  repo "looks current" - all three were stale and a session built a real
  feature (ticket 24.7) into a
  plugin Claude Code had already fully removed from `enabledPlugins`.
  `ccw doctor`'s `hook` line now names the live plugin directly (`found via
  cc-capture@cc-warehouse: ...`) as a faster check than reading settings.json by hand -
  a stale/orphaned plugin's leftover cache can no longer be mistaken for it. See
  `harness/tickets/24-make-capture-work.md`'s "24.7 DONE" section for the full account.
- Python 3.12+, **stdlib-only runtime**. Tests may import pytest, nothing else
  third-party.
- **Oracle tests before implementation.** Never port tests from the specimen suite.
- `uv` for everything (`uv run pytest`, `uv run pyright`, `uv run ruff check`). On the
  principal's Mac, tests and checks go through `tr-run` (`tr-run -- uv run pytest ...`).
  pyright strict + ruff are merge gates from commit one. Strict mode is enforced via
  `typeCheckingMode = "strict"` in pyproject; the pyright CLI has no `--strict` flag,
  so where contract docs say "pyright --strict" read "pyright in strict mode".
  **`ruff format` is not used here (#13310):** the code was never laid out by it, so it
  rewrites whole files. Never run it on a file; `ruff check` is the only ruff gate.
- Every file write is tmp-file + `os.replace` (DESIGN R2). No deletes outside the
  projections/shares rebuild module (R4). Sources and stored objects are read-only.
- Session/transcript data is NEVER deleted or mutated by anything, ever.
- **NOTHING IS EVER DELETED FROM `~/.claude` (principal, verbatim, 2026-08-04:
  "I do NOT want you to delete anything from `~/.claude`. You do not have my
  permission to delete anything from `~/.claude`.").** Not deleted, moved,
  emptied, pruned, rotated or "cleaned up", by this project or by anything an
  agent runs on its behalf. Ticket 27.9 used to say "clear `~/.claude`" and is
  WITHDRAWN; every gate it was waiting on went green on 2026-08-04, so a future
  session will find the preconditions satisfied and MUST NOT read that as
  permission. Older notes in this repo say `~/.claude` "is scheduled to be
  wiped" and use it to justify urgency; that is SUPERSEDED. The archive being a
  proven second copy is the win, and a second copy is added, never traded.
  **ONE EXCEPTION, 2026-10-10, by the principal's own word (cc-warehouse-main Q7, "Move
  them"):** the three scheduled-job logs `~/.claude/logs/ccw-{sweep,repair,archive}.log`
  were MOVED (hash-verified) to `~/CODE/CaptainCodeAU/cc-warehouse-isolinear/launch-agents/logs/`,
  where the jobs now write. Their absence from `~/.claude/logs/` is that move, not a breach.
  The rule otherwise stands unchanged.
- **`~/CODE/my-claude-code-transcripts` HAS BEEN DELETED, BY THE
  PRINCIPAL, SO THE RULE ABOUT THAT FOLDER, AND ONLY THAT RULE, IS DISCHARGED. DO NOT RE-ADD
  IT AS A LIVE PROHIBITION.** It changes nothing in "NOTHING IS EVER DELETED FROM `~/.claude`",
  which stands. `~/CODE/claude-code-transcripts` is a different folder that exists, and this
  gives no leave to touch it. `~/CODE/CaptainCodeAU/claude-code-transcripts` is the frozen
  SPECIMEN repo and a different thing entirely. The names differ by one word, so check which
  one you are looking at. The full record: `CLAUDE-changelog.md`.
- **`ccw` IS INSTALLED AS A FROZEN SNAPSHOT, so editing this repo does NOT change what
  the capture hook runs.** After any change you want the hook to pick up, from the repo
  root with the venv active: **`uv_tool_reinstall_current_project --no-extras`**.
  No mode flag is needed, and naming one yourself is worse: `pyproject.toml` carries
  `[tool.uv-tool] install-mode = "frozen"`, the function reads it and prints
  `pyproject.toml pins this project to frozen installs`, so the command cannot drift from
  what the project requires.
  WHY FROZEN (principal ruling 2026-08-03): an editable install makes `~/.local/bin/ccw` a
  live view of `src/`, so a half-finished edit or a branch switch becomes the system-wide
  capture path at every session end.
  THE PIN IS ADVISORY, so VERIFY rather than trust it. uv itself ignores `[tool.uv-tool]`;
  only the principal's shell functions honour it; it is inert on any other machine; and an explicit
  `--editable` overrides it. Two instruments that cannot both miss:
  - `ccw doctor` prints an `install` line with the mode AND the directory it is running
    from. This reads `cc_warehouse.__file__`, which is where the code actually loaded.
    **RUN IT FROM OUTSIDE THE REPO, or it answers about the wrong binary.** This
    repo's `.envrc` sources `.venv/bin/activate`, so any shell
    that has `cd`-ed here puts `.venv/bin/ccw` ahead of `~/.local/bin/ccw` on PATH
    and `ccw doctor` then truthfully reports **`editable`** - about the venv copy,
    which is NOT what the hook runs. The unambiguous form:
    `env -u VIRTUAL_ENV PATH="$HOME/.local/bin:/usr/bin:/bin" ~/.local/bin/ccw doctor`,
    which reports `frozen`, agreeing with `direct_url.json`.
  - PEP 610 records what uv did:
    `find ~/.local/share/uv/tools/cc-warehouse -name direct_url.json -exec cat {} \;`
    -> `"dir_info":{}` frozen, `"dir_info":{"editable":true}` not. Use `find`, NOT a glob:
    the file sits four levels down under a version-stamped `.dist-info`, and a glob that
    misses prints NOTHING, which reads as "no editable flag" and therefore as frozen. That
    is the dangerous wrong answer, silently.
- The 7 workflow journals (409,059 bytes; they carry no `sessionId`, so ruling (a)
  keeps them out of session folders) live in the archive at
  `<archive>/_not-sessions/journals/` (ticket 25, hash-verified).
- Public repo: commit as the GitHub noreply
  (`git -c user.name='CaptainCodeAU' -c user.email='69835039+CaptainCodeAU@users.noreply.github.com'`);
  never commit personal data (real username, machine names, personal paths); tests
  and docs use generic placeholders.
- No em-dashes in any authored text (docs, comments, commit messages). ASCII
  punctuation in code tokens.
- Never start a Bash command with `cd`; prefer `git -C` / absolute paths.
  **CORRECTED 2026-09-28 (measured, and confirmed by the dotfiles session that owns
  the wrappers):** this line used to say Bash-tool `rm`/`cp`/`mv` bypass the shell
  safety wrappers and deletions are permanent. They do NOT: the shell snapshot carries
  the wrappers into Bash-tool calls (dotfiles measurements 2026-06-08 and 2026-09-24),
  a `~/.local/bin/rm` PATH shim (since 2026-09-04) sends even script and `xargs`
  deletes to the Trash, and a Bash-tool `rm -r` on 2026-09-28 printed "Trashed ...
  recover: Finder -> Put Back". Two things still hold: get explicit confirmation before
  deleting anything, and `test -e` after every `rm`, because inside the sandbox the
  Trash move can fail (afpAccessDenied) and leave the file in place. What the guard
  cannot see is a SCRIPT that rewrites a file's contents; never use one to reach an
  effect the deletion hook has just refused.
- **Never walk the whole archive from the Mac** (`find`, `fd`, `du`, `ls -R`, `grep -r` or
  `rg` from the archive root): the drive is on the network, so it runs for many minutes, and
  under `engage-heavy` it blocks every other session's heavy work meanwhile. Look in the one
  folder you need, ask the catalog, or ask Network_Plan-main to list the files on the server.
  `ccw`'s own verbs and scheduled jobs are not meant here.
- **Know what you left running.** Before each reply, check every background command you
  started: stop it once its answer is no longer needed, and look at one that has run for 5
  minutes. Another session must never have to tell you (the principal, 2027-01-01).

## Layout

- `contract/` the five LOCKED contract documents + `contract/diagrams/` | `docs/`
  user-facing guides (`sharing-and-redaction.md`,
  `operations.md` - what runs on a schedule on THIS machine, every SessionStart/
  SessionEnd hook, and the external consumers of `ccw doctor`'s output;
  `agent-setup-contract.md` - written FOR an AI agent to read and act
  on, not a human: what a machine needs to have `ccw`/`cc-capture` correctly set
  up, how to detect each gap, which fixes are safe to apply directly and which
  need to ask the operator first. Meant to be dropped into a fresh Claude Code
  session by a detection script on another machine;
  `reference-config.toml` - every config.toml key, hand-maintained, commented
  with its built-in default, meant to be copied and edited rather than read by
  `ccw` itself) | `harness/prompts/` role
  prompts | `harness/tickets/` slice tickets | session scratch
  and working notes: not in this repo; where they go is
  ~/CODE/CaptainCodeAU/CaptainCodeAU-isolinear/reference/companion/COMPANION.md | `tools/` tracked scratch tooling that is
  NOT part of `ccw`: outside `src/`, so not subject to pyright strict, the oracle
  suite or the packaging test (both `pyproject.toml`'s sdist `exclude` and
  `tests/test_packaging.py`'s `FORBIDDEN_DIRS` name it explicitly).
  `tools/ccstats/`, a read-only session-statistics collector; see `tools/ccstats/README.md`. | `cc-warehouse-architecture/` the
  code-architecture review board (SOURCE.md is canonical, index.html is
  rendered from it by `/architecture`; owned by that command, outside
  `/refresh`'s sweep scope).
  CLAUDE.md stays at repo root: Claude Code only auto-loads it from here.
- Warehouse DATA lives outside this repo (default `~/cc-warehouse-data`); code and
  data never share a directory.
- **The principal's names for the folders (his words,
  cc-warehouse-main Q13: A). Use these names, each with its path, never "share archive"
  or "PADD archive". "CCW" is optional.**
  - Network drive: `/Volumes/mac`
  - CCW Archive folder on the network drive: `/Volumes/mac/cc-warehouse-archive`
  - CCW Data folder on the network drive: `/Volumes/mac/cc-warehouse-data` (not there
    as of 2026-11-22; the live data folder is the local one)
  - CCW Archive folder on the local machine: `~/cc-warehouse-archive` (deleted by the
    principal; gone)
  - CCW Data folder on the local machine: `~/cc-warehouse-data`
  Label a comparison by direction: which side is missing what.

## THE MAIN GOAL: move to the one server (record #11540)

The principal: "remember this entire task of moving to the one server as the
primary thing that we need to do" and "Everything else can be done on the side." Every
session starts from #11540's current stage and works its next step first. Other work goes
on the side, and a fault comes first only when it blocks the current stage or could lose
data. When a stage ends, ask him for the next one straight away: stages 2 to 6 each need his
yes. He must never have to remind a session of this.

## Current phase

v1 closed. The tool is in daily use, released on PyPI, and the work now is the
main goal above. `CHANGELOG.md` says what each version changed, and its `Unreleased` part what
the next one brings.

**This section is a pointer, not a changelog.** Where each kind of fact lives:

- what is open, and what is next -> the project's engage records (`engage-go open-work`) and
  the captain's log (`engage-go handoff`); never a list in this file
- decisions and the reasons behind them -> `contract/DESIGN.md` section 15 (append-only)
- measurements and what each slice found -> `harness/tickets/<nn>-*.md`, each with dated notes
- what runs on a schedule, the hooks, and who reads our output -> `docs/operations.md`
- architecture candidates -> `cc-warehouse-architecture/SOURCE.md`
- this file's own status notes of July to November 2026 -> `docs/status-history.md`

## Settled, and easy to undo by mistake

Each of these cost something to learn. The full account is in the place named.

- **A satisfied gate is not consent.** Every destructive step needs the principal's word at the
  moment of running, however green its checks. Ticket 27.9 (clearing `~/.claude`) stays withdrawn.
- **The old vault stays in the code** (`store.py`, `keep_objects`, default on). It is off on this
  Mac by config, and is the safety net of any install that did not turn it off. Ruled;
  not reopened without a new reason (ticket 27.8).
- **Which copy of a session is current** is decided by one rule, `build.head_rank_cte`, by what
  the payload says and never by the order of arrival. The archive's files and the catalog must
  follow the same rule (ticket 29; DESIGN 15, 2026-12-26).
- **`tests/golden/matrix-anchor` is never regenerated to make a change pass.** It moved twice,
  each by a recorded ruling with the difference measured first (`tests/test_matrix.py`).
- **`ccw doctor`'s exit code and its `Uncaptured: <N> session` prefix are read by other tools.**
  `tests/test_doctor_external_contract.py` pins them; the rest of its wording may change.
- **A figure that is always above zero on a healthy install never fails a check.** The uncaptured
  count and the sidecar lines are information only (tickets 24.7 and 38).
- **A new folder beside a transcript is announced, never ignored.** `sidecars.py` lists the known
  names and `archive.COPIERS` must have a copier for each (ticket 38).
- **Every archive folder is made by `archive.make_folder` or `make_below`,** which check the
  root's marker at that moment, so a drive that went away is never remade on the local disk.
- **Other projects still run an old exporter's hook** (`export_transcript.sh`). It cannot
  touch this archive, and the principal ruled "leave them" (2026-08-21).

## Standing lessons (most have a fuller form in HARNESS section 8)

- **Slice completeness is not contract completeness.** The oracle suite was written from the
  tickets, the tickets from the slice list. A green suite proves the code matches the TESTS;
  only reading the CONTRACT against the CODE proves the tests cover the contract.
- **A ticket's finding list is evidence, not a specification.** Across 12a and 12b, four of
  ten carried findings were mis-stated. Re-derive every finding by execution first.
- **The same defect class recurs across modules.** Fixing one instance of the private-config-
  reader bug would have left a live redaction leak in `ccw share`. Census the class.
  Sharpened (slice 14): a census performed on ONE file is still an instance fix.
  The F6 overclaim in the compact note was fixed and written up as a class fix, citing this
  very lesson, while its twin sat live in the HTML emitter of the same module - green,
  because the oracle test called one emitter and not the other. Knowing the lesson does not
  apply it. Test shared behaviour across BOTH emitters by construction.
- **Non-destructiveness is a precondition, not an intention.** Prove a backup before touching
  its original, so the worst outcome of a future defect is a refusal rather than a loss.
- **A green suite is a statement about the inputs you imagined.** 639 tests and three
  gates did not contain a payload with a lone surrogate, because nobody invents one.
  Run the product on real data before believing it works.
- **A read-only-looking command must be proved read-only.** `ccw sweep -h` printed no help
  and imported 13,836 sessions into a real warehouse. Exit 0 plus output is NOT evidence nothing happened; the test that
  catches it asks whether the world changed. Fixed at the dispatcher, because per-verb
  guards are only as complete as whoever remembered to add them.
- **Prove a sandbox with a read-only verb before running a writing verb in it.**
  A session ran `ccw sweep --config <sandbox>` to reproduce a finding;
  most verbs ignore `--config` (backlog 28.26), so the sweep ran against the REAL
  warehouse and wrote a stray folder into the real archive. `ccw doctor` or `ccw status` under the same flags would have
  shown the real paths in their `config` line first. The safe sandbox is
  `HOME`/`XDG_CONFIG_HOME`/`CCW_ROOT` pointed into a scratch dir, the shape
  `tests/conftest.py` uses, and the first command in it is always a read-only one.
- **A status note can go stale the same day it was written, and a session can act
  without recording that it did.**
  Caught only by checking the
  actual state (`diff` the installed file against the repo copy, compare install
  mtime to the commit, `git log origin/master..HEAD`) instead of trusting what the
  file claimed. A note that says "not yet done" is a claim about the past, not a live
  fact - verify it the same way you'd verify any other read-only-looking claim.

`/refresh` (in `.claude/commands/`) is the currency sweep; `/architecture` owns the review
board and is outside `/refresh`'s scope; `/dashboard` builds and opens the live ccstats
dashboard (`tools/ccstats/dashboard.py`), project-scoped, not part of either sweep. Claude Code's
memory is not used on this system (the principal;
memory freeze D-20260929-A01), so nothing here is read from a memory
file: cross-project notes are engage records. Sibling project: `../cc-vantage`.
