# cc-warehouse: status history, July to November 2026

These two sections stood in `CLAUDE.md` until 26 Dec 2026 and are kept word for word. They
are HISTORY: many of their "open" and "next" lines were done long ago, and nothing here is a
queue. What is open now: the project's engage records. What holds now: `CLAUDE.md`.

## Current phase

**v1 is CLOSED (2026-07-24).** Every slice in the DESIGN section 16 build order landed and
carries its milestone tag: slice-01..13, with slice 12 split into 12a (containers) and 12b
(content), 14 tags in all. Gates green at that point (ruff, pyright strict, 403 tests
at v1 close; the live count moves with the suite and is not restated here) and
zero forward-looking "lands in slice N" promises left in `src/`.

The DESIGN section 16 **v1 exit review was held and closed** the same day. It found two
contract-vs-code gaps that no DONE annotation, milestone tag or green test could surface,
and the principal ruled on both: `ccw project` was implemented 1-of-5 against the section 7
table (which silently broke the per-project config feature, since DESIGN 8 names
`ccw project show` as the way to get the registry id it is keyed by), and the dispatcher
accepted an undocumented internal `notify` verb. Both closed. The two rulings the review
left open, `--hljs` and `--theme`, were also taken and closed that day.

**This section is a STATUS POINTER, not a changelog.** It was compacted on 2026-07-24 from
158 lines after a census showed its per-slice narrative was a LOSSY duplicate of records
that own those facts more completely (one slice-03 finding was in HARNESS and the ticket
but had never made it here at all). Nothing was lost; the detail lives at:

- **per-slice records, retros, process lessons** -> `contract/HARNESS.md` section 8 (append-only)
- **what each slice did, its findings and their outcomes** -> `harness/tickets/<nn>-*.md`
  (each carries a dated DONE annotation; findings keep their original wording with the
  verified outcome appended)
- **decisions and the reasoning behind them** -> `contract/DESIGN.md` section 15 (append-only)
- **architecture candidates and their states** -> `cc-warehouse-architecture/SOURCE.md`

## OPEN / next (no silent omissions)

- **THE ACTIVE TRACK is tickets 22-27, defined 2026-08-03, in that order. 22 through 26
  are CLOSED; 27 is the only one left and it is UNBLOCKED.** 22 protect the unprotected
  (DONE 2026-08-03) -> 23 `ccw doctor` + sweep `--dry-run`/`--quiet` (DONE 2026-08-03) ->
  24 make capture work (DONE 2026-08-04; 24.7 DONE 2026-08-23, see below) -> 25 rescue the only
  copies (DONE 2026-08-04) -> 26 prove then back up (DONE 2026-08-04, including 26.4) ->
  27 collapse to one folder (CORRECTED 2026-08-20, was stale here: **27.1 DONE
  2026-08-05** (`ccw reindex` shipped) and **27.2 DONE**, verdict "catalog is
  disposable for sessions and labels, NOT YET for aliases" - see the ticket file
  for the real-data comparison. **27.3 DONE 2026-08-20**: `keep_objects = false`
  is live in `~/.config/cc-warehouse/config.toml` (operator's explicit go-ahead
  at the time, per this ticket's own requirement), verified with a real Claude
  Code session that the vault stopped growing while the archive kept working -
  see `contract/DESIGN.md` section 15, "2026-08-20, ticket 27.3". **27.4's
  non-destructive half (rename `objects/` aside, exercise) was RUN 2026-08-20
  and FOUND A REAL BLOCKER, then the blocker was FIXED the same session:**
  `ccw build` failed 4 of 21,460 sessions with `objects/` renamed away,
  root-caused (after a first, corrected misdiagnosis) to ticket 29's
  ALREADY-OPEN "Mechanism 1" - head selection could promote a catalog row
  whose payload the archive folder does not actually hold, because it picked
  "the newest INSERT" instead of "the newest PAYLOAD". **Ticket 29 mechanism
  1 is now DONE**: `build._heads`/`head_for_short` rank by payload recency
  (`COALESCE(last_ts, captured_at)`) instead of insertion order - see
  `contract/DESIGN.md` section 15, "2026-08-20, ticket 29 mechanism 1". The
  full 27.4 exercise was re-run after the fix and passed clean end to end
  (`ccw build`: 4 failed -> 0 failed against the same real corpus); `objects/`
  was restored afterward. **27.4 IS DONE. THE DELETE HAS BEEN RUN, and this
  paragraph said the opposite until 2026-08-21.** It read "the DELETE ITSELF
  was still not run and still needs the principal's explicit word", which by
  then was false, and a stale pending-destructive note is the exact shape that
  gets a destructive step done twice. Re-verified first-hand on 2026-08-21,
  four ways: `~/cc-warehouse-data/` now holds only `catalog.sqlite`, `locks`
  and `logs` (52 MB) with NO `objects/` and no renamed-aside copy anywhere
  under `$HOME` at depth 2; `ccw doctor` reports `keep_objects=False`, "capture
  is working" and "0 problems in the 25 most recently captured folder(s)"; the
  archive holds 22,130 session folders and 22,137 payload `.jsonl` (9.3 GB);
  and 40 catalog sessions sampled at random resolved to a real archive payload
  40 times out of 40. `OPENING-PROMPT.md` (written 2026-08-21) already recorded
  it as closed, so the drift was between documents, not about the fact.
  **27.5-27.7 CLOSED 2026-08-22. 27.8 was attempted, measured, and reverted -
  it is NOT done.** 27.5 (whether `root` moves into the archive): decided
  AGAINST by the principal, after 27.6's guard read found that merging would
  make every `ccw archive --to <archive_root>` call trip the existing
  "must not be the warehouse itself" refusal; no code changed. 27.7 (`ccw
  verify` becomes archive integrity) turned out to already be shipped and
  tested; only the ticket's paperwork was stale. **27.8 (retire `store.py`)
  is blocked on a real finding, not an oversight**: `keep_objects: bool =
  True` is still the tool's shipped default project-wide (only this
  machine's config overrides it), so the vault code is not dead in general.
  Flipping that CODE default (tried on the principal's word, oracle-tests-
  first) broke 7 pre-existing tests, all genuine resilience tests (an
  unwritable archive, a deleted archive JSONL) - it would have removed a
  safety net from every install that sets `archive_root` without explicitly
  opting into `keep_objects = false`, inverting R5 (today's default IS the
  conservative branch). Reverted cleanly; full suite re-confirmed green.
  Retiring `store.py` for real needed a bigger call: dropping `keep_objects` as
  a feature and making `archive_root` mandatory. **THAT CALL WAS MADE
  2026-08-23: the principal chose to keep both** (the vault stays as a
  write-time safety net for any install that has not explicitly turned it
  off). **27.8 stays NOT DONE, `store.py` stays, and this is not open for
  re-litigation without a new explicit reason.** See
  `harness/tickets/27-collapse-to-one-folder.md` and `contract/DESIGN.md`
  section 15 ("2026-08-22, ticket 27.5/27.6" and "...27.8") for the full
  account, and `harness/tickets/29-which-copy-is-the-current-one.md` for the
  unrelated ticket 29 material this section also used to point to.
  **THE RULE 27.4 WAS UNDER STILL STANDS FOR EVERY FUTURE DESTRUCTIVE STEP:
  a green gate is not consent, and the principal's word is needed at the moment
  of running.** 27.9 WITHDRAWN AND STAYS WITHDRAWN).
  28 is the backlog register (nothing dropped silently), including the go-public audit.
  Read the ticket files; they carry the measurements and the blast-radius checks behind
  each step.
- **TICKET 26 IS COMPLETE (2026-08-04) AND THAT IS WHAT UNBLOCKS 27, so read this before
  touching 27.** 26.1-26.3 closed the integrity and containment gates; **26.4 put the
  archive on the external drive and VERIFIED it independently of the copy tool**, hashing
  both sides in full: 116,433 of 116,433 files, both manifests digesting to
  `ee1996858860...`. The archive exists in two places for the first time, which is the
  property every destructive step in 27 was waiting on. **A SATISFIED GATE IS NOT CONSENT**
  (the whole reason 27.9 exists as a withdrawn ticket): 27's two DESTRUCTIVE slices need
  the principal's word at the moment of running, and 27.9 is not to be done at all.
  Still owed on 26 and it is the principal's to do by hand: a `BACKUP-PROVENANCE.json`
  beside the copy, since this machine's sessions cannot write to that volume (macOS TCC
  refuses even `ls`, re-tested 2026-08-05).
- **CAPTURE IS LIVE. This list said "capture has never run automatically" and that is now
  FALSE (corrected 2026-08-05).** The plugin wrapper is repointed at `ccw hook` through an
  explicit resolved path (never `uv tool run`, which is what broke it), the operator's
  `/plugin` update has landed, and the evidence is first-hand: `~/.claude/logs/ccw-hook.log`
  holds successful captures, `ccw doctor` reports "capture is working", and
  `ccw archive --verify` grew from 19,224 to 19,230 folders with 0 problems, matching the
  hook's own success count exactly. `com.captaincodeau.ccw-sweep.plist` covers the sessions
  a hook cannot see (24.5). **STILL OPEN inside 24: 24.7**, the session-start capture
  freshness signal. There are 0 `ccw` references in `~/.claude/settings.json` and none of
  the 7 SessionStart commands is a ccw check, so a capture that silently stops would still
  not announce itself at session start; the CI watch is the shape to copy.
  **THE "0 `ccw` references" CLAIM ABOVE IS STALE, corrected 2026-08-18 from outside this
  repo.** `~/.local/bin/ccw-watch` (a different repo, `fifty-shades-of-dotfiles`) now runs
  at SessionStart on this machine and its own settings.json command string contains the
  substring `ccw`, so 24.7's stated freshness gap is at least partly closed by something
  this repo does not own or control.
  **24.7 IS NOW FULLY DONE, 2026-08-23, owned by this project rather than borrowed from
  `ccw-watch`.** A new `SessionStart` hook, `ccw-freshness-check.py`, ships in
  `plugins/cc-capture/hooks/` (THIS repo, registered in that plugin's own `hooks.json`
  beside the existing `SessionEnd` capture hook) and reads `ccw doctor`'s own PASS/FAIL
  verdict, escalating on how many consecutive session-starts in a row it has been broken,
  clearing the moment it is fixed. **It was FIRST built in the wrong place** -
  `gz-claude-code-plugins`, home of `claude-transcript-exporter`, a plugin already retired
  since ticket 28.19 moved cc-warehouse's real plugin into this repo on 2026-08-10
  (`4b8dde4`, installed as `cc-capture@cc-warehouse`; `~/.claude/settings.json`'s
  `enabledPlugins` has no entry at all for the old slug) - and redone here once that was
  found. Also corrected from the ticket's own literal wording after running the first draft
  against real data: it does NOT alarm on the raw `Uncaptured: N session(s)` figure, which
  sits at 250-350 on this machine permanently and which `doctor.py` itself treats as
  non-blocking - a threshold on that number alone printed ALERT every session on a
  perfectly healthy install. Ticket 28.19's own entry in `harness/tickets/28-backlog.md` was
  itself stale (recorded open when it had shipped two weeks earlier) and is corrected too.
  Full account: `harness/tickets/24-make-capture-work.md`'s "24.7 DONE 2026-08-23" section.
  **`ccw doctor`'s TEXT OUTPUT IS THEREFORE A PUBLIC
  COMPATIBILITY SURFACE, not an internal detail**: `ccw-watch` parses the `hook` line's
  wording and the `Uncaptured: N session(s)` figure with a regex. Changing that wording or
  dropping that figure breaks an external consumer silently.
  **HALF STALE, corrected 2026-09-28 (ticket 44): `ccw-watch` stopped calling `ccw doctor`
  on 2026-09-07 (its own header says so) and now only checks the plugin is installed.**
  The surviving consumer is this repo's own `ccw-freshness-check.py`, which reads the exit
  code and the literal `Uncaptured: <N> session` prefix. That prefix is still pinned
  (`tests/test_doctor_external_contract.py`); the rest of the line changed in 44b
  (sub-agents moved to `ccw status`). See `docs/operations.md`.
  The ORIGINAL `ccw-watch` dependency was also the
  direct cause of the `_hook_commands` SessionEnd-scoping bug fixed the same day
  (`CHANGELOG.md` 0.1.2): `ccw-watch`'s own command string is what tripped it, by
  containing the substring `ccw`. Separately, a weekly `launchd` job,
  `com.captaincodeau.ccw-archive`, now runs `ccw archive --to /Volumes/mac/cc-warehouse-archive`
  (Sunday 05:00; it targeted `~/cc-warehouse-archive` at 03:00 until ticket 44 moved the
  archive to the network drive, 2026-09-29; the local tree was frozen from then and deleted by the principal 2026-11-02) beside the pre-existing daily `com.captaincodeau.ccw-sweep`; see ticket 30
  for the incremental-rebuild work that job's cost motivated. And the competing exporter
  this repo used to run alongside (`export_transcript.sh` -> a separate, unrelated
  `claude-code-transcripts` tool, writing a second copy of every session) is retired as of
  the same day, confirmed by enumerating all hooks in `~/.claude/settings.json`: `cc-warehouse`
  is now the only thing capturing Claude Code sessions on this machine.
  **THAT LAST CLAIM IS FALSE AND THE INSTRUMENT BEHIND IT WAS TOO NARROW, corrected
  2026-08-21.** Enumerating `~/.claude/settings.json` cannot see a hook registered in a
  PROJECT-LOCAL `.claude/settings.json`, and 17 of them still register a `SessionEnd` hook
  running `export_transcript.sh`. Population: 135 `settings*.json` under `~/CODE`
  (explicit walk, maxdepth 7); control token `export_transcript` hit 17, so the count is
  from a proven instrument. 16 such scripts exist and every destination string in them
  resolves to `~/CODE/claude-code-transcripts` (14 tilde form, 1 absolute, 1 stale pointing
  at a different home dir). A prior session recorded this as 12; that undercount came from
  a shallower walk that missed two `.worktrees/` copies and a duplicated project dir.
  `cc-warehouse` is the only thing capturing INTO THE WAREHOUSE, which is the property that
  matters here; it is NOT the only exporter still armed on this machine.
  **THOSE 17 WERE THEN INVESTIGATED IN FULL AND THE OPERATOR RULED "LEAVE THEM"
  (2026-08-21). The count is 16, not 17, and my own 17 was the overclaim this time.**
  The 17th is `~/CODE/Scaffoldings/fifty-shades-of-dotfiles/.claude/settings.minimal.json`,
  a filename Claude Code never reads, whose referenced script does not exist either. Inert
  twice over. Of the 16 armed, 15 target this machine's home. All 17 registrations are on
  `SessionEnd`. **CORRECTED 2026-10-09: 13 carry matcher `prompt_input_exit|logout|other`;
  3 have NO matcher and so fire on every SessionEnd, `/clear` included**
  (`Ideas/GitFoot_DetailedSpec_GSD`, `Ideas/my_claude_code_scaffolding` - the one targeting
  another home dir - and `PRD_Storage/GitFoot_Copy_(w Docs)`).
  **The scripts write nothing themselves.** They shell out to
  `claude-code-transcripts json <path> -o ~/CODE/claude-code-transcripts -a --json`, so the
  behaviour is the CLI's, not the hook's. Read that CLI's 26 source files with a proven
  control: **ZERO destructive calls** (no `rmtree`, `os.remove`, `.unlink(`, `shutil.move`,
  `os.rmdir`), so it cannot destroy anything; it only READS `~/.claude` on this path; and it
  cannot reach `~/cc-warehouse-data` or `~/cc-warehouse-archive` at all. It DOES
  `mkdir(parents=True)`, so it recreates `~/CODE/claude-code-transcripts` on first fire, FLAT
  as `<uuid>/`, not `Project/uuid/` (that shape came from the plugin's `hook` subcommand).
  **They also barely ever fire.** Measured two ways with control-proven instruments
  (`~/.claude/projects` and the archive): 12 of the 16 projects have never had a session at
  all, 3 more have a project dir holding zero sessions, and the only one with sessions
  (`~/CODE/CaptainCodeAU/SCRIPTS/devtools-snippets`) last had one 2026-07-10. Cost per fire,
  measured by running the exact command into a scratchpad on a 976,062-byte transcript:
  **0.30s wall, 7 files, 1,992 KiB**, no browser, no network, no log. On that evidence the
  operator chose to leave all 16 in place; fixing them is per-project hook config in 16
  unrelated repos and is not this repo's code to change.
  **UNRESOLVED, recorded not explained away:** a prior session's note says this hook was
  "CONFIRMED FIRING as recently as 2026-08-18". That could not be reproduced. No hooked
  project had a session near that date in either instrument, and the folder that would have
  held the evidence was deleted before the check.
  **WORTH KNOWING, and it is this repo's own documented hazard on someone else's tool:**
  `claude-code-transcripts` is installed **EDITABLE** (`"dir_info":{"editable":true}`)
  against `~/CODE/CaptainCodeAU/claude-code-transcripts`, the frozen SPECIMEN repo. The live
  binary those 16 hooks invoke is therefore a live view of that repo's `src/`. That is
  exactly the failure mode the frozen-install rule above exists to prevent for `ccw`, and it
  is one more reason not to edit the specimen.
- **TICKET 25 IS COMPLETE (2026-08-04). The only-copies are rescued.** `ccw import
  --from DIR` shipped, and the live run imported **4,756 payloads with 0 failures** in
  10m22s: the archive went 14,472 -> 19,226 folders and `ccw archive --verify` reports
  **19,224 folders, 0 problems**. The 7 workflow journals are in at
  `<archive>/_not-sessions/journals/`, hash-verified, originals untouched. The legacy
  tree has 0 files modified (F9). Ticket 26.2's gate reads **0 payloads whose content is
  not in the archive**; the 7 remaining hash misses are all strict PREFIXES of copies the
  archive holds in full, which is why that gate had to be reformulated (a hash miss is
  not a content miss, and as written it could never have reached 0).
  **The acceptance census reads 8, and all 8 are IN the archive** (6 under their
  payload's `sessionId` rather than their legacy folder name, 2 under `_not-sessions/`).
  Genuinely absent: 0. The census keyed on the directory name, which is path-as-identity;
  F4 is why the product does not. Fix the census, never the import.
- **Ticket 29 opened and half closed the same day.** Mechanism 2 is DONE (`86394d3`):
  `archive.write_session_folder` used to refuse a smaller payload's JSONL and then render
  that same refused payload over the folder's markdown, HTML and manifest. Found by
  VERIFYING a throwaway import that had reported 7,671 stored / 0 failed / exit 0.
  **Mechanism 1 is OPEN and unscoped, and now PROVED rather than suspected (2026-08-05).**
  A probe inserted a NEWER copy then an OLDER copy of one `session_uuid`: `build._heads`
  returned the OLDER as the single head. `catalog._latest_version` picks the right
  supersedes TARGET, but a head is "a row no other row supersedes", so the newest INSERT
  is the head whatever the payload says. Harmless for the archive folder now; still wrong
  for `ccw status`, `ccw render --session` and any future search. Do not touch
  `catalog.add_session` or `build._heads` without scoping it with the principal first.
  **The docstring beside it USED TO CLAIM THE OPPOSITE** ("a late-imported old export
  therefore never displaces the newer copy"), which would have told the next reader this
  was closed; corrected in `8435aeb`, docstring bytes only.
- **v1.1 flag groups: COMPLETE 2026-08-01.** All four slices landed the day they were
  defined: 14 per-variant matrix, 15 chrome + date-locale, 16 truncation, 17 the
  `--since`/`--until` window. Tags slice-14..slice-17. The regression anchor at
  `tests/golden/matrix-anchor` outlives the run and future slices reuse it: it pins
  the four projected files, so a slice that moves DEFAULT output breaks it ON PURPOSE.
  Never regenerate it to make a change pass. It moved twice, both times by a recorded
  principal ruling with the delta measured first; the two rulings are written beside
  the anchor in `tests/test_matrix.py`.
- **ARCHIVE-FIRST LAYOUT decided 2026-08-02** (DESIGN 15 entry; R1 and R4 amended in
  section 14). The product is a READABLE archive: the folder tree is the deliverable,
  each session folder holds its own JSONL beside the projections, `objects/` retires,
  and the catalog becomes a disposable index. Tickets 18 (real-data coverage) then 19
  (the layout itself), in that order - a migration is the worst moment to meet a new
  entry type. This is closer to a version cut than a slice.
- **Ticket 18 (real-data coverage): DONE 2026-08-02.** Every entry and content-block type
  a payload carries now renders something; anything the parser does not name renders a
  marker AND increments the manifest's new top-level `unrecognised` key (principal ruling,
  option 4: NOT a third `loss` amendment, because a rendered entry is not a lost one).
  Verified read-only over all 13,836 objects: 0 unrecognised, 0 parse failures, anchor
  untouched. **Ticket 19 is NEXT and is not started; it needs scoping with the principal.**
- **Ticket 20 (thinking withheld): DONE 2026-08-02.** Closed the open ruling ticket 18
  carried. The 41,458 empty `thinking` blocks now fold their count into the phase caption
  (8,709 added lines corpus-wide, not the 41,458 a per-block marker would cost), the
  manifest gains a top-level `withheld` block, and `--thinking-withheld
  {caption|marker|off}` lets the operator overrule the default. The text was never
  delivered to this machine: Claude Code stopped writing it at v2.1.69 (2026-03-05), and
  it is a MODEL property, zero of 25,470 opus-4-8 blocks ever carried text.
- **CONTRACT NARROWED 2026-08-02 (principal ruling, DESIGN 15 block 1 non-scope).** The
  frozen "no thinking key" decision protects the absence of a toggle for whether thinking
  RENDERS, not the absence of the word in a key name. The oracle fence enforcing it was
  narrowed to the decision and now asserts the protected property directly instead of
  matching a substring. Renaming the key to dodge the check was offered and rejected.
- **Ticket 19 (archive-first layout): the EXPORT works; the archive is NOT LIVE.**
  Done 2026-08-02: 19a naming, 19b zone config, 19c folder writer, 19d migration, 19e
  integrity check, 19f project.json, 19h the `ccw archive` verb.
  **"6 of 7 slices" was a MISLEADING framing of mine, corrected 2026-08-02.** It was 6 of
  7 slices in MY CUT, and the cut covered BUILDING an archive, not LIVING in one.
  **CORRECTED AGAIN 2026-08-03 (ticket 22.4): the paragraph that stood here was STALE and
  would have had a future session re-implement shipped features.** It claimed "`capture.py`
  still calls `store.put`, so every new session lands in the old store and the archive
  drifts until someone re-runs the verb by hand". That was true before slice 19k. It is
  now FALSE: `capture.py:168-169` calls `_archive_source` and `_archive_subagents_of`
  UNCONDITIONALLY on the fresh-identity path, and `_archive_source` writes the archive
  folder synchronously inside the hook (its docstring explains why the detached render
  child must not be the thing that makes a session safe). `sweep.py` routes through
  `capture.capture_transcript` "exactly as the hook does", so a sweep populates both trees
  and files sub-agents under their parents. THREE things this list called missing are
  already built: dual-write, sub-agent capture (ticket 21), and the read half of an index
  rebuild (`archive.py:647` `read_projects`, which no verb calls; ticket 27.1 adds
  `ccw reindex`). Still genuinely open: 19g `share`, `status`/`relocate`/`project` on
  archive labels, retiring `objects/`, and reconciling `ccw verify` with ruling (b) which
  says it BECOMES archive integrity (today it is `ccw archive --verify` and plain `verify`
  still checks the vault).
  **THE REASON NOTHING WAS CAPTURED WAS THAT NOTHING INVOKED CAPTURE, and ticket 24 FIXED
  IT (corrected 2026-08-05; this paragraph used to be in the present tense).** `ccw hook`
  is still absent from `~/.claude/settings.json`, and that is CORRECT rather than a gap:
  it is registered by the `claude-transcript-exporter` plugin's `hooks.json`, so grepping
  settings.json alone reports a false 0. The plugin wrapper is the instrument to read.
  **RUN AT SCALE:** `~/cc-warehouse-archive` (the old local archive, retired by ticket 44 and deleted by the principal 2026-11-02) held 13,829 folders + 57 `project.json`,
  built in 6 minutes with 0 failures and verified with 0 problems, twice (the second run
  proved idempotence). **NOTHING HAS BEEN SWAPPED**: `~/cc-warehouse-data` is untouched
  and still the live warehouse; hook, sweep and build still write there. The swap is an
  open decision for the principal and should come last.
- **NEXT after those: v1.1 proper**: FTS5 + `ccw search` (session AND message hits) + HTML archive
  search + `ccw import`/inbox; **then v1.2**: `ccw mcp`. `ccw import` adopts slice 17's
  window definition when it lands.
- **Pre-release, not pre-v1**: DESIGN 15 item 6 (PyPI name re-check before the repo goes
  public) and item 7 (registry backup/export story).
- **Named v1.1 candidate, recorded not dropped**: honouring the reader's OS setting via
  `prefers-color-scheme` for SHARED pages. Same reader-respect argument that decided
  `--hljs`; needs a light palette designed and the highlight.js token colours re-checked
  for contrast.
- **Ticket 28.13 DONE 2026-08-23.** The architecture review held 2026-07-24 at `1517bba`
  was found 2026-08-21 to be anchored to a commit that no longer existed (the repository
  was deleted and re-created on 2026-08-10 for the go-public audit, ticket 28.20, which
  rewrote history). A fresh review re-derived every card at HEAD `4824098` (257 commits),
  using 5 parallel Explore agents in place of the named review skill
  (`/mattpocock-skills:improve-codebase-architecture`, not enabled in this session), plus
  a new lens for `archive.py` - a 900+ line module the archive-first rewrite (tickets
  19-30) added entirely after the last review, never looked at by this board before.
  Two agent-reported findings were independently re-verified from source and turned out
  to be LIVE BUGS rather than architecture debt, and were fixed the same session:
  `write_subagent` silently dropping a same-size, content-different re-capture with no
  record anywhere (sub-agents have no manifest.json, so this was worse than the
  session-writer twin ticket 30 had just fixed - genuinely invisible, F6), and
  `ccw share --out` having no guard against writing inside the warehouse's own
  `objects/`/`projections/` trees, unlike its `ccw render --out` sibling (F9; both
  `share.py` write sites use `force=True`, so this was a real overwrite path). The
  board's new top recommendation, C12, is exactly this: one shared replace-if-larger
  primitive instead of three copies that can (and did) drift independently. Full account:
  `cc-warehouse-architecture/SOURCE.md`'s "2026-08-23 - FRESH REVIEW" change-log entry.
- **Ticket 32 DONE 2026-08-23**: the detached render child (SPEC section 2.5/5) can fail
  with ZERO trace - real live incident the same day, found via `ccw doctor`'s desync
  check, fixed by hand (`ccw render --session s:<key>`), then closed for good. Shipped
  (1) `__main__.py`, used only by the two detached children, now logs any otherwise-
  uncaught exception to `logs/capture.jsonl` before re-raising, WITHOUT touching SPEC
  section 5's locked "all stdio to DEVNULL" line (a first instinct that would have);
  (2) a new verb `ccw repair`, deliberately NOT a flag on `ccw doctor` (which stays
  read-only by construction and is `ccw-watch`'s external compatibility surface),
  that shares doctor's own bounded recency scan (`doctor.desync_detail`, promoted
  public) and re-renders whatever it flags. Verified on real data (0 problems, wrote
  nothing). NOT wired into any scheduled job yet - a system-level change outside this
  repo, left for the principal. Full account:
  `harness/tickets/32-detached-render-child-visibility.md`.
  **THAT LAST SENTENCE IS STALE, corrected 2026-09-01 (ticket 36).** A
  `com.captaincodeau.ccw-repair` launchd job now exists and is loaded (`ccw repair
  --quiet`, daily 12:45, 15 minutes after `ccw-sweep`'s 12:30 so the two never
  contend for the same catalog lock). It was added by the principal at some point
  between this ticket's 2026-08-23 close and today - the exact date is not
  recoverable from the plist itself (no timestamp field, and filesystem mtime is
  not evidence of authorship date) - but the job is real, currently loaded, and
  its own header comment cites this exact ticket by name. See `docs/operations.md`
  for this job and its two siblings (`ccw-sweep`, `ccw-archive`) together in one
  place, including schedules, exact commands and log locations - added because a
  2026-09-01 session had to re-discover all three from scratch by reading plists
  one at a time, which is exactly the gap `docs/operations.md` exists to close.
  **THE TIMES ABOVE ARE STALE, corrected 2026-12-25:** repair runs daily at 15:30 and the
  sweep at 02:00; `docs/operations.md` holds the current schedule.
- **Ticket 33 DONE 2026-09-01**: `hidden` used to follow the summary-candidate
  signal directly, so a session started by a slash command and then run
  autonomously (no further typed user text, so no summary candidate) was hidden
  from rendering even with substantial real work - confirmed on the live archive
  up to 1,010 lines / 216 assistant turns, permanently unrendered with zero
  warning. Principal ruling narrowed `contract/SPEC.md` section 8's hidden rule
  (amendment recorded there and in `contract/DESIGN.md` section 15) so a session
  only stays hidden when it ALSO shows no substantial assistant engagement. 13 of
  597 previously-hidden catalog rows flipped to visible and were re-rendered; 574
  correctly stayed hidden. Full account: `harness/tickets/33-hidden-flag-recovers-real-sessions.md`.
- **Ticket 34 DONE 2026-09-01**: two defects found by a red-team review of a live
  false alarm, both fixed the same day. (1) `build.py`'s `_mirror` and `cli.py`'s
  `_mirror_to_archive` each swallowed their own render exception, hiding it from
  a correctly-designed handler one frame up in both callers (`build()`'s
  per-head R10 handling, `_render_session`'s notify-and-exit-1 contract) -
  exactly the shape FINDINGS F7 and DESIGN section 13 already forbid; the
  swallows were removed, not replaced with new logging, since the outer
  handlers already report correctly once they can see the failure. (2) `ccw
  doctor`'s desync check could not tell "genuinely broken" from "captured
  moments ago, still queued behind `ccw sweep`'s post-capture `build.build()`
  call" - measured live: one session took 7m14s from capture to fully rendered
  inside a 446-session batch, and `ccw-watch`'s RED banner fired 24 seconds
  after that session was captured, mid-queue. `doctor._desync` now treats a
  folder as pending (not blocking) only when every one of its problems is a
  missing-generated-file problem AND either the sweep/build lock is held
  (`store.lock_is_held`, new) or the folder was captured within the last 120
  seconds - any other problem shape (hash mismatch, bad manifest, altered
  sub-agent, bad folder name) is always real regardless of timing. Full
  account: `harness/tickets/34-swallowed-render-errors-and-batch-false-alarms.md`.

- **Ticket 38 DONE 2026-09-08, shipped as 0.1.3. Slices 38a-38f; 38g is NOT DONE and
  needs its own ruling.** Claude Code writes several folders beside every transcript and
  this product copied exactly one of them (`subagents/`), asking for it BY NAME, so it
  never noticed the others arriving. `tool-results/` had been accumulating since
  2026-05-08: measured before the fix, 1,067 dirs / 2,084 files / 135.7 MB, of which
  **65.4 MB appears in no transcript at all**. `tool-results/` and `workflows/` are now
  mirrored into the session folder under their original relative paths and listed in
  `manifest.json` as `tool_results` and `workflows`.
  **THE GENERAL DEFECT MATTERS MORE THAN THE TWO NAMES, and it is what the fix is
  shaped around.** Nothing in the product ever ENUMERATED what sits beside a transcript,
  so a new sibling could appear and the archive would quietly stop being complete.
  `src/cc_warehouse/sidecars.py` is now the one list of known names, and
  `archive.COPIERS` is fenced by two oracle tests: a name without a copier fails the
  suite, and so does a copier naming a function that does not exist. Anything else beside
  a transcript lands in a `sidecars.json` NOTICE in the session folder, is reported by a
  new informational `ccw doctor` line, and raises ONE desktop notification the first time
  it appears. **The doctor line is deliberately NON-BLOCKING**: it never moves the exit
  code, so neither `ccw-watch` (greps `^\s*FAIL`) nor `ccw-freshness-check.py` (reads the
  exit code) can ever see it, both pinned by tests running their REAL sed/grep commands.
  That is the ticket 24.7 lesson: a figure that sits permanently non-zero on a healthy
  install must not paint a banner.
  **Three sub-agent bugs were found while doing it, none of them in the ticket's
  title:** the sub-agent dir was located from the transcript's FILE STEM (so a
  `<uuid>.orphaned-<n>-<hash>.jsonl` found none of its sidecars); the hook's glob was not
  recursive, so `subagents/workflows/wf_<id>/agent-*.jsonl` (432 files, 211 transcripts)
  was reached only by the daily sweep; and `sweep._archive_subagent` computed the project
  dir as a fixed three levels up, deriving a label from `wf_<id>` for those same 211.
  **Ruling (d) was refined by execution and the refinement is recorded**: "no transcript
  BESIDE this dir" is not "no transcript ANYWHERE", so a stranded dir whose uuid the
  archive already holds goes into its real session folder rather than into
  `_not-sessions/stranded-sidecars/`. New config keys, both default ON:
  `archive_tool_results` and `[notify] desktop_alerts`.
  **0.1.3 bumps `renderer_version`, so the first build or sweep after upgrading
  re-renders the whole tree once** - that is the run that populates the two new manifest
  keys. Full account: `harness/tickets/38-sidecars-tool-results-and-unknown-siblings.md`'s
  DONE block; rulings (c)(d)(e) in `contract/DESIGN.md` section 15.

- **Ticket 39 IS SHIPPED, LIVE, AND CLOSED, 2026-09-08.** 39g's reinstall and live
  back-fill were run with the operator's explicit go-ahead: `ccw` is frozen `0.1.4`
  on this machine (confirmed via `ccw doctor`'s `install` line and PEP 610's
  `direct_url.json`), a real `ccw sweep` against the real archive reported
  `31031 items, 16 stored, 3344 with sidecars, 0 failed` and triggered a clean
  full-corpus re-render, and `ccw archive --to ~/cc-warehouse-archive --verify` (the old local archive, retired by ticket 44 and deleted by the principal 2026-11-02)
  reports `29593 folders checked, 0 problems`. Real post-run coverage:
  `Prompts: 1489/28940 session(s) have prompts.jsonl, 649 reference paste-cache
  files`. Full account: the ticket's "TICKET 39 IS SHIPPED AND LIVE" block at its
  very end. Everything below this point is the build history leading up to that,
  kept for the record.
  **39f added the `archive_history_prompts` config key** (gating the combined
  `_process_history`/`_plan_history` pass in one line, same shape as its three
  siblings) **and one new corpus-wide, non-blocking check**: `status.paste_gap`/
  `paste_line`, wired into `ccw status` and a new `ccw doctor` "prompts" line,
  mirroring `sidecar_gap` exactly. Full account: that ticket's `39f DONE` block.
  39b
  archives the stores keyed by SESSION ID rather than by location:
  `~/.claude/file-history/` (**1,056 dirs, 929,845,225 bytes**, and 23 sampled
  snapshots appear in their own session's transcript ZERO times) and `~/.claude/todos/`.
  New leaf module `src/cc_warehouse/external.py`, new config key
  `archive_file_history` (default ON), new manifest keys `file_history` and `todos`.
  **The live back-fill has NOT been run and must not be until 39b ships**: the
  installed frozen `ccw` is 0.1.3 and does not write those keys, so two versions would
  churn every folder's manifest. Order: version bump, frozen reinstall, then one
  back-fill.
  **The plan was corrected twice by measurement** (recorded in the ticket): it expected
  ~5% of `file-history/` dirs not to be bare session uuids and today NONE are (1,056 of
  1,056, control-proven); and it expected catalog-driven discovery, which cannot see
  either of the two cases its own risk table requires reporting, so the code scans and
  joins instead (DESIGN 15, "2026-09-08, ticket 39"). 42 dirs are stranded.
  Ticket 38's machinery was WIDENED, not twinned: one `COMPANION_MANIFEST_KEYS` map
  over four names.
  **39c adds the OTHER half of "archive what a session points at": a whole-file,
  content-addressed snapshot of `~/.claude/history.jsonl`** under
  `_not-sessions/history-jsonl-snapshots/<sha256_12>.jsonl` (new
  `archive.write_history_snapshot`/`history_snapshot_path`), taken as ONE pass per
  `ccw sweep` run rather than per-session - unlike 39b's stores, this file is not
  keyed by session id at all, so there is nothing to loop a hook or per-transcript
  pass over. A new non-blocking `ccw doctor` `history` line (same posture as
  `sidecars`, ticket 38 ruling (e)) reports whether the live file is currently
  protected. Verified against the real 6,599,428-byte source file, written only into
  a scratch archive_root. No version bump and no manifest change, so none of 39b's
  live-back-fill hazard applies to this slice.
  Full account: that ticket's `39c DONE` block.
  **39d adds the per-session split: `archive.split_history_by_session` groups
  `history.jsonl`'s RAW LINES by `sessionId` (never re-serialized through
  `json.dumps`), `archive.write_prompts` writes each session's slice to
  `prompts.jsonl` (fixed name, `store.write_if_changed` so a later extraction fix
  can rewrite it), and `archive.prompts_record` gives it its own manifest shape
  `{present, sha256, bytes, lines}` - a single file, not a companion directory, so it
  is wired separately into `_with_prompts`/`folder_is_current`/`_prompts_problems`
  rather than reusing `COMPANION_MANIFEST_KEYS`.** 39c's sweep functions were RENAMED
  (`_snapshot_history`/`_plan_history_snapshot` -> `_process_history`/`_plan_history`)
  to do both jobs from the SAME read of `history.jsonl`, since 39e needs the same
  parsed rows too and a second parse per sweep would defeat the point.
  `SIDECAR_ARCHIVED_ACTIONS` gained `"archived-prompts"` so a sweep that splits into
  an already-rendered folder is re-rendered in the same run, not the next one -
  confirmed by removing it and watching the corresponding test go red.
  A `sessionId` with no matching archived folder (~14% measured) is silently
  skipped: 39c's whole-file snapshot is the backstop, so nothing is lost. Verified
  against the real 6,602,393-byte source file: 1,649 distinct sessionIds, 18,358
  lines grouped, 0 skipped, one real session's grouped bytes exercised end to end
  in a scratch archive_root (removed afterward). Test count 1,437 -> 1,465.
  Full account: that ticket's `39d DONE` block.
  **39e adds the paste-cache gather**: `archive.paste_hashes_by_session` is a
  SEPARATE second pass over the SAME `history.jsonl` bytes `_process_history`
  already read, pulling each row's EXTERNALISED `pastedContents` content hashes
  (the INLINED shape needs no lookup - its text already lives in `history.jsonl`).
  `sweep._gather_pastes` copies each referenced `paste-cache/<hash>.txt` into the
  session's own `pastes/` folder, widening `COMPANION_MANIFEST_KEYS` to a fifth
  name rather than inventing a manifest shape, since `pastes/` holds zero or more
  files like `tool-results/`/`file-history/` already do - a shared hash lands
  under every session that referenced it. A hash missing from `paste-cache/` (272
  of 2,186 measured live) is counted and reported (`"pastes-missing"`), never
  fatal. Verified against the real machine, writing only into a scratch
  archive_root: 2,186 distinct referenced hashes, 1,914 present, 272 missing,
  byte-identical on the present ones. Test count 1,469 -> 1,506. Full account:
  that ticket's `39e DONE` block.

- **Ticket 39's remaining slices, PLANNED and NOT STARTED.** The archive keeps
  what a session SAID and not what it POINTED AT. Measured: `~/.claude` is 6.7 GB, ccw
  archives the 4.2 GB of `projects/` only. Outside it and unhandled:
  `file-history/` (1,010 session-keyed entries, 911 MB, bytes verified absent from the
  JSONL), `history.jsonl` (18,295 rows, 100% carrying a `sessionId`), `paste-cache/`
  (reachable only through `history.jsonl`; **272 of 2,186 referenced hashes are already
  gone**), and `todos/`. Separate from 38 because these are siblings of `projects/`, not
  descendants of a transcript, so discovery is catalog-driven and never walks
  `~/.claude`. Rulings: archive ALL of file-history; `~/.claude/MEMORY/` (317 MB) is
  ticket 40, not this one. Full plan and slices 39a-39g:
  `harness/tickets/39-archive-what-a-session-points-at.md`.
  **UPDATE 2026-09-08 (ticket 39g, repo-only half): code complete (39a-39f), version
  bumped `0.1.3` -> `0.1.4` in `pyproject.toml` and `uv.lock`, CHANGELOG entry written.
  The frozen reinstall and the live back-fill are still pending the operator's explicit
  go-ahead at the moment of running** and were deliberately NOT done as part of this
  paperwork slice.

- **2026-11-02: project memory is archived, and two more sidecars are known.** Each
  project's `~/.claude/projects/<dir>/memory/` is copied by `ccw sweep` into its label
  folder: `_memory/` (latest) and `_memory-history/` (every version), never removed when the
  source is deleted (principal's ruling; DESIGN 15 "2026-11-02 - project memory"). The
  source-tree walk still skips `memory/` as sessions. `auto-mode-classifier-error.txt` and
  `subagents/agent-<id>.prefix.json` are archived too. `store.atomic_write` no longer makes a
  temp name starting `._`, which the Samba share refuses. Evidence: `harness/HANDOFFS.md`,
  sixty-third entry.
