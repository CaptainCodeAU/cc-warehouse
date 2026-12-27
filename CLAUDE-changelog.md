# Changes to CLAUDE.md

How CLAUDE.md itself changed, and the history taken out of it. Add each entry at the bottom, never edit an old one.
Status notes taken out before this file existed: `docs/status-history.md`.

## 2026-12-27 2:19 PM · 56f634ee · false and old words out
Why: the files every session reads at its start hold what is true now (engage#10129, #13557). Decided by: Gavin, "Q34: A", engage dd3f0343 Q34. Rows with the evidence: cc-warehouse-isolinear workbench/plans/2026-12-27-clean-instruction-files-rows.md. Line numbers are the old file's. 24966 bytes became 18386.

- line 22, history: "by the principal 2026-12-17 (ccw" became "by the principal (ccw".
- line 30, history: "(moved here 2026-08-10, ticket 28.19)" became "(ticket 28.19)".
- line 38-40, history: "all three were stale on 2026-08-23 and a session built a real feature (ticket 24.7) into `claude-transcript-exporter@gz-claude-code-plugins`, a plugin Claude Code had already fully removed from `enabledPlugins` two weeks earlier." became "all three were stale and a session built a real feature (ticket 24.7) into a plugin Claude Code had already fully removed from `enabledPlugins`.".
- line 43-44, history: "(fixed the same day, `src/cc_warehouse/doctor.py`'s `enabledPlugins` gate)" was cut.
- lines 74-129, history: the whole block below was cut to 8 lines. Its clause that `~/CODE/claude-code-transcripts` "is gone from that path too" is no longer true: the folder exists again since 2026-10-14.
- line 139-140, history: "Proved by execution: with `doctor.py` deliberately corrupted in the checkout, the installed `ccw doctor` still ran." was cut.
- line 142-143, history: "(`--frozen` and the pin were added there 2026-08-04 by a separate session)" was cut.
- line 148, history: "`.envrc` (tracked 2026-08-21) sources" became "`.envrc` sources".
- line 151-152, history: "Seen and misread as a rule violation on 2026-08-21." was cut.
- line 160, history: "I shipped exactly that bug here on 2026-08-03." was cut.
- line 163-164, history: "The interim copy `~/cc-warehouse-journals/` (2026-08-03) is gone from this Mac (checked 2026-11-22)." was cut.
- line 184, history: "(grows during the build)" was cut.
- line 187-188, history: "and since 2026-09-01 `operations.md`" became "`operations.md`".
- line 189-190, history: "since 2026-09-06 `agent-setup-contract.md`" became "`agent-setup-contract.md`".
- line 194-196, history: "(ticket: cross-project design with `fifty-shades-of-dotfiles`, 2026-09-06); also since 2026-09-06 `reference-config.toml`" became "; `reference-config.toml`".
- line 198-201, history: "(recommended weeks earlier, never actually built until a sibling project was found genuinely blocked waiting on it - see harness/HANDOFFS.md); install and quickstart guides are still NAMED HERE BUT DO NOT EXIST, corrected 2026-08-02 after this line claimed four for weeks)" became ")".
- line 202, history: "(filled in Phase 2)" was cut.
- line 204-205, history: "(the old git-ignored `temp/` moved to the companion 2026-11-15)" was cut.
- line 208-211, history: "Added 2026-08-21 for `tools/ccstats/`, a read-only session-statistics collector that used to live in `temp/` and was one `rm -rf temp/` from being lost with no history; see" became "`tools/ccstats/`, a read-only session-statistics collector; see".
- line 218-219, history: "(his words, 2026-10-09; carried here 2026-11-22, cc-warehouse-main Q13: A)" became "(his words, cc-warehouse-main Q13: A)".
- line 225-226, history: "(deleted by the principal 2026-11-02; gone)" became "(deleted by the principal; gone)".
- line 232, history: "The principal, 2026-12-25: "remember" became "The principal: "remember".
- line 241, history: "v1 closed on 24 July 2026." became "v1 closed.".
- line 262-263, history: "Ruled 2026-08-23; not reopened" became "Ruled; not reopened".
- line 277, false: "**Sixteen other projects still run" became "**Other projects still run".
- line 286-287, history: ": two understated, one mis-classified, one whose mechanism was the reverse of the assumption." became ".".
- line 290, history: "Sharpened 2026-08-01 (slice 14)" became "Sharpened (slice 14)".
- line 298-299, history: "; 11 of 13,836 real sessions had one, and the first `ccw build` at scale failed on 9 (2026-08-01)." became ".".
- line 300-301, history: "R10 is why it was diagnosable: the batch named each failed item and carried on instead of aborting on the first." was cut.
- line 303-304, history: "(2026-08-01): eight of ten verbs never checked for the flag." became ".".
- line 308, history: "2026-09-28: a session ran" became "A session ran".
- line 310-311, history: ", removed to the Trash on the principal's word." became ".".
- line 316-322, history: "2026-09-10: `OPENING-PROMPT.md` and a ticket file both said ticket 42 #6 was "coded, tested, NOT yet reinstalled - needs the operator's go-ahead," and a separate paragraph said ticket 28.11 was "committed locally, NOT yet pushed or reinstalled." Both were already false by the time they were read - the prior same-day session (2026-09-09, its own `HANDOFFS.md` entry titled "two calls made without asking") had already run the reinstall and the push, just never updated the prose to say so. Caught three separate times in one session, only by checking" became "Caught only by checking".
- line 331-332, history: "(the principal, 2026-09-30: "We are not using claude code's memory on this system"; memory freeze D-20260929-A01)" became "(the principal; memory freeze D-20260929-A01)".

### Lines 74-129, word for word

History. The rule it held is discharged, and nothing in it is leave to delete anything.

- **CLOSED 2026-09-07. `~/CODE/my-claude-code-transcripts` HAS BEEN DELETED, BY THE
  PRINCIPAL, AND THIS RULE IS DISCHARGED. DO NOT RE-ADD IT AS A LIVE PROHIBITION.**
  He said so in his own words, unprompted, when asked directly: he deleted it believing
  the transcripts had already been absorbed. The 2026-08-21 sweep recorded below is what
  turns that belief into evidence, and it is strong (6,460 of 6,462 exact sha256 matches,
  2 strict supersets, 0 genuinely absent). Verified absent 2026-09-07: not at that path,
  nowhere under `$HOME` at depth 3, not in `~/.Trash`. `~/CODE/claude-code-transcripts`
  (the other name, below) is gone from that path too. The ONLY survivor is
  `~/CODE/CaptainCodeAU/claude-code-transcripts`, which is the frozen SPECIMEN repo and a
  different thing entirely, so the naming warning below still matters.
  **WHAT WAS NEVER MEASURED, recorded so nobody later claims full proof:** the sweep
  predates the deletion, so it proves the content was absorbed AS OF 2026-08-21, not that
  nothing arrived afterwards and went with the tree. Bounding evidence, gathered
  2026-09-07: a census of all 108,568 files under `~/CODE` found 157 mentions of the
  path and exactly TWO that are scripts rather than prose, both hand-run CLI tools inside
  the frozen specimen (`migrate_project.py` takes it as an `--archive-path` DEFAULT,
  `reconcile_sessions.py` names it only in `--help` text). No launchd job, hook or cron
  referenced it. The tree was already static at sweep time. A human hand-running
  `migrate_project.py` in that window is NOT excluded by any of this; it is judged
  unlikely, and that judgement is an inference, not a measurement.
  **THE RECORD BELOW IS KEPT IN FULL** because it is why the delete was safe, and because
  the reasoning is reusable. Everything from here down is the state as it stood BEFORE
  the deletion.
  It looked like the retired exporter's leftovers and was called "dead weight"
  in-session on 2026-08-03. It was not. Measured that day: of its 7,698 session folders, **4,756 are in NEITHER
  `~/.claude/projects` NOR the archive**, 4,754 of them with a recoverable `.jsonl`
  (392.2 MiB), spanning 2026-02-14 to 2026-07-03, and **4,141 predate the warehouse's
  first capture (2026-05-01)**. Instrument: distinct UUID folder names minus both other
  sets, deduplicated (a `duplicates/` subtree inflates a naive walk from 4,756 to 9,541).
  Ticket 25.4/25.5 imports them; nothing may remove the tree before that lands and is
  verified. `~/CODE/claude-code-transcripts` (224 MB, the 16 legacy per-project hooks)
  was measured the same day and holds ZERO sessions absent from both, so it is genuinely
  redundant; the two names differ by one word, so check which one you are looking at.
  **THE GATE THIS RULE WAS WAITING ON IS NOW SATISFIED, MEASURED 2026-08-21.** Ticket
  25.4/25.5 landed 2026-08-04 and the tree was re-swept end to end. Today it measures
  **3.38 GiB, 6,462 sessions**, not 6.5 GB / 7,698; `du` and the apparent byte sum agree,
  so nothing is hidden by compression. `ccw import --from ~/CODE/my-claude-code-transcripts
  --dry-run` reports **6,462 items, 0 would be stored, 0 written** (6,461 would-skip plus
  1 would-keep-not-a-session). Cataloged is not recoverable, so every payload was ALSO
  byte-compared against the archive folders directly: **6,460 exact sha256 matches, 2 where
  the archive holds a strict superset (the tree copy is a byte prefix), 0 genuinely absent.**
  Seven first read as absent and were the F4 path-as-identity census bug again, keyed on the
  DIRECTORY NAME; re-resolved by content hash across all 23,731 archive jsonl, 6 are filed
  under the payload's own `sessionId` and 1 under `_not-sessions/imported/`. The tree is also
  STATIC: newest session content is 2026-07-24, the only newer files are two `.DS_Store`, and
  a controlled sweep of 55,329 script/config files found NOTHING that writes to it (the 16
  `export_transcript.sh` hooks all target `~/CODE/claude-code-transcripts`, the other name).
  Unresolved and stated as unresolved: the drop from the recorded 7,698 folders to 6,462.
  No session folder left any project dir after 2026-07-24 (all 54 project mtimes are
  <= that date), and the root mtime of 2026-08-14 is indistinguishable from a Finder
  `.DS_Store` rewrite. It does not move the verdict, because the rescue import ran
  2026-08-04, before that date. **A SATISFIED GATE IS NOT CONSENT, AND THAT PRINCIPLE
  STANDS UNCHANGED FOR EVERY FUTURE DESTRUCTIVE STEP even though this particular gate is
  now closed.** It was honoured here: the measurements did not authorise the delete, the
  principal did, in his own words, and no agent performed it. Same standard as ticket
  27.4, and the same standard applies next time.
