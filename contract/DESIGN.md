# DESIGN - cc-warehouse v1 architecture

**Status:** Phase 1 contract document, 2026-07-17. Implements the scope locked in
`BRAINSTORM.md` under the constraints of `FINDINGS.md`, preserving the `KEEP` column of
`SPEC.md`. Built by the process in `HARNESS.md`. An implementer should be able to build
from this document without asking questions; a reviewer should be able to reject code by
pointing at a numbered rule in section 14.

**Mission (one line).** Funnel every AI conversation, from any source, into one
immutable content-addressed warehouse, projected into uniform human- and
agent-consumable files, durable and findable forever, immune to project renames.

**Locked foundations** (from BRAINSTORM; restated because rules below depend on them):
Python 3.12+, stdlib-only runtime; pyright --strict + ruff clean from commit one; every
write tmp-file + `os.replace`; session identity = sha256; SQLite catalog; public repo,
PyPI + git distribution; macOS + Linux/WSL2; no server/daemon in v1 (the v1.2 MCP
recall server is the one planned exception), no transcript mutation, no embeddings
until after v1.1 ships (someday bucket), no Windows.

---

## 1. On-disk layout

One warehouse root (default `~/cc-warehouse-data`; the repo and the data never share a
directory). Everything under it is owned by `ccw`:

```
<root>/
  objects/<hh>/<sha256>.jsonl      immutable store: raw session payloads, named by
                                   their own sha256, sharded by first 2 hex chars.
                                   Written once, never modified, never deleted.
  objects/<hh>/<sha256>.zip        (v1.1) imported exporter bundles, same rules.
  catalog.sqlite                   the catalog + registry (section 3). Session rows
                                   are rebuildable from objects/ + a rescan; the
                                   REGISTRY (labels, merges, alias history, flags) is
                                   live user state that a rebuild cannot re-derive,
                                   so the catalog is treated as live data backed by
                                   SQLite's own atomicity (backup story: section 15).
  projections/<label>/<YYYY-MM-DD>_<slug>_s-<hash12>/
      transcript.md                the 4 mandatory files (section 6)
      transcript.compact.md
      conversation.html
      conversation.compact.html
      manifest.json                per-session render manifest: config used, counts,
                                   loss telemetry (exporter-style), source hash.
  config.toml                      OPTIONAL data-root config overlay; overrides the
                                   XDG file key-by-key (section 8)
  shares/<name>/                   static-site share outputs (section 9)
  inbox/                           (v1.1) drop folder for exporter zips
  inbox/processed/                 (v1.1) ingested bundles, moved not deleted
  locks/                           O_EXCL lock files for sweep-class operations
  logs/capture.jsonl               append-only capture/audit log
```

Projection directory names are human-browsable conveniences ONLY (label + date + slug +
short hash); the hash suffix makes them collision-free and greppable. Nothing parses
them; the catalog is the source of every mapping (FINDINGS F4, F5). `projections/` and
`shares/` are disposable: `ccw build --rebuild` regenerates them from objects + catalog.

## 2. Identity

- **Session identity** is `sha256(raw payload bytes)`. Short citation key
  `s:<first 12 hex>` appears in projection dir names, manifests, search results, and
  is the universal cross-tool reference (cc-vantage contract). On the (astronomically
  rare) 12-hex prefix collision, the newer session's stored short key extends until
  unique (16, 20, ... hex); `s:` lookups resolve by unambiguous prefix match, so
  existing citations stay valid. Re-captured unchanged
  sessions hash identically: no-op. A grown JSONL (append-only) hashes differently: it
  becomes the session's new latest VERSION; versions of one Claude Code session UUID
  are linked in the catalog, newest is canonical for projections, all are kept.
- **Project identity** is a registry row ID, never a path or display name. Paths are
  time-stamped alias claims. Display labels are mutable strings suggested at first
  sight by the specimen's derivation logic (SPEC section 3) and editable via
  `ccw project rename` (a label edit, nothing moves).
- **Bundle identity** (v1.1): layer 1 sha256 of the zip, layer 2 manifest
  `chatId`+`exportTime`, layer 3 `chatId` linking re-exports as versions.

## 3. Catalog schema (v1 sketch; Phase 2 freezes the DDL in schema.sql)

```sql
project(id INTEGER PK, label TEXT NOT NULL, created_at TEXT NOT NULL,
        retired INTEGER NOT NULL DEFAULT 0)
project_alias(id INTEGER PK, project_id -> project, path TEXT NOT NULL,
        kind TEXT NOT NULL,          -- 'cwd' | 'encoded_dir' | 'label_claim'
        first_seen TEXT, last_seen TEXT, UNIQUE(path, kind))
session(hash TEXT PK,                -- full sha256
        short TEXT NOT NULL UNIQUE,  -- s: citation key, 12 hex
        project_id -> project,
        source_kind TEXT NOT NULL,   -- 'claude_code' | 'web_export' (v1.1) | ...
        session_uuid TEXT,           -- Claude Code session id (version-links copies)
        supersedes TEXT REFERENCES session(hash),  -- older version of same uuid
        slug TEXT, git_branch TEXT, cwd TEXT,
        first_ts TEXT, last_ts TEXT,               -- from JSONL internals, never mtime
        size_bytes INTEGER, line_count INTEGER, skipped_lines INTEGER,
        summary TEXT, hidden INTEGER NOT NULL DEFAULT 0,   -- warmup/no-summary
        captured_at TEXT NOT NULL, resolution_source TEXT) -- payload_cwd/jsonl_cwd/...
capture_event(id INTEGER PK, at TEXT, session_hash TEXT, action TEXT,
        -- 'stored' | 'skipped_unchanged' | 'superseded' | 'error'
        elapsed_ms INTEGER, detail TEXT)
```

Rules baked into the schema: soft flags instead of deletes (`retired`, `hidden`);
timestamps from payload internals; every listing/search/build reads ONLY these tables
(FINDINGS F5). FTS5 tables arrive in v1.1 as derived, droppable indexes.

## 4. Capture pipeline (v1)

```
SessionEnd payload (stdin)                     ccw sweep [--source DIR]
  |  ccw hook                                    |  scans ~/.claude/projects for
  v                                              v  jsonls the catalog lacks
read payload -> validate -> read transcript bytes
  -> sha256                                     (same path from here)
  -> hash in catalog?  yes -> log+notify "skipped/unchanged" -> maybe open folder -> exit
  -> atomic write objects/<hh>/<sha>.jsonl   (tmp + os.replace; no-op if exists)
  -> parse ONCE: cwd, uuid, slug, branch, timestamps, summary, line counts
  -> resolve project: alias lookup -> hit = project_id
       miss = create project (label from SPEC-3 derivation) + alias rows
  -> catalog transaction: session row (+ supersedes link if same uuid known)
       + capture_event
  -> notify ok (elapsed ms, resolution source)   [desktop | voice | webhooks | log]
  -> spawn detached render child: ccw render --session s:<hash>
       child: build 4 files + manifest atomically into projections/...,
              notify error on failure (its only surviving signal),
              reveal folder only after files exist (opt-in)
```

Properties, mapped to findings: identity-idempotent (F1, F3), atomic everywhere (F2),
registry attribution (F4), single parse into the catalog (F5), errors report-and-stop
per item (F7), hook shares 100% of its code with the CLI (F8), nothing deletes (F9).
`ccw sweep` uses the same store routine per file, takes a `locks/sweep` lock, continues
past item failures with an end report (SPEC section 9), and is safe to run any time.

**Wiring on the principal's machine (decided 2026-07-17): BOTH capture paths.** The
plugin thin-wrapper (primary; owns the `CCW_*` env) and a direct `settings.json`
SessionEnd entry (always-on backstop for plugin-cache breakage) are BOTH registered.
Claude Code hooks are additive, so both fire; hash idempotence makes the second a
no-op, and a **duplicate-notification suppression window** keeps it silent: when a
capture_event for the same session hash landed within the last few seconds, the later
invocation logs action `duplicate-invocation` and emits no notifications. Sweep is the
third net. Switch-over is a clean cut on migration day (no old-tool overlap; the
parallel-probation option was explicitly rejected).

## 5. Sources (v1: one; designed for more)

`source_kind` is a first-class column, the store accepts any blob, and render/search
dispatch on it. v1 implements `claude_code` (JSONL). v1.1 adds `web_export` (exporter
zips via `ccw import`: content-sniffed zip/dir/jsonl, inbox sweep, 3-layer dedupe,
move-to-processed, never delete). Future kinds (Cowork etc.) are new adapters behind
the same interface: `parse(payload) -> normalized conversation + metadata`.

## 6. Render pipeline: the 4-file projection

One parser produces a **normalized conversation model** (turns, phases, blocks) shared
by all emitters. Semantics carried from the specimen per SPEC section 6/7: task
notifications are machinery, compact-summary continuations merge into their prompt,
Stop-hook-feedback prompts are excluded from headers/indexes, tool blocks keep their
typed rendering, commit detection feeds commit cards, copy-as-markdown payloads equal
the transcript.md fragments byte for byte.

The four files (all mandatory, per session, exporter v8.10.1 is the visual/structural
reference):

| File | Contents |
|---|---|
| `transcript.md` | full: header card + collapsed details block, `***` separators (Quick-Look-safe), grouped research phases (caption, duration, tool counts), thinking in ```` ```md ```` fences, tool rows with raw JSON in nested details |
| `transcript.compact.md` | conversation only + variant note; optional breadcrumbs (config, default off) |
| `conversation.html` | single-page HTML: collapsible turns and phases, per-block copy-as-md, sticky toolbar, width/font toggles, elapsed times, Catppuccin-derived palette. PERSONAL projections are not fully self-contained: highlight.js from CDN with graceful onerror fallback is the ONE permitted external reference (matching the exporter). SHARED pages INLINE the vendored highlight.js instead and carry ZERO external references (decided 2026-07-24, section 15 item 8) |
| `conversation.compact.html` | conversation-only page, same chrome |

Fixed policies (locked in brainstorm): thinking + tool calls ON in full variants;
thinking label TYPE and CAPTION stored separately, joined with `|` at render time;
system-reminder blocks COLLAPSED in full variants, STRIPPED in compact variants,
config-overridable for PERSONAL projections only (share builds ignore the override,
section 9); message anchors are unique (turn ordinal + short content hash, fixing
SPEC's `make_msg_id` collision); `manifest.json` records config, counts, and loss
telemetry so "did we lose anything" is always answerable (exporter principle). The
`loss` key set is skipped_lines + truncated_blocks + truncated_chars + unencodable_chars
(amended twice on 2026-08-01: section 15's block 3 added the truncation pair, and the
lone-surrogate ruling the same day added the last). The manifest also carries a
TOP-LEVEL `unrecognised` block, `{count, types}`, added by ticket 18 (section 15,
2026-08-02) and deliberately NOT a third `loss` amendment: every entry it counts
rendered a marker, so nothing was lost, and filing a rendered entry under loss would be
the guarantee drift F6 exists to ban. It answers a different question, "has the format
moved since the last census". A third top-level block, `withheld`
`{thinking_blocks}`, was added by ticket 20 the same day and answers a THIRD question:
what never arrived. `loss` is what we dropped, `unrecognised` is what the format grew,
`withheld` is what upstream stopped sending. It is counted at every display position,
because what the emitters draw is a choice and the count is a fact. A fourth top-level
key, `subagents` (ticket 21, 2026-08-03), lists this session's sub-agent transcripts as
`{agent_id, sha256, bytes}`. It exists so a DELETED sub-agent folder is detectable:
without it verify sees five valid files, a matching source hash and a correct folder
name, and reports clean. A session with none carries an empty list, never a missing key,
so a reader can tell "none" from "this manifest predates the feature". A fifth top-level
key, `renderer_version` (ticket 30, 2026-08-18), is `cc_warehouse.__version__`. It exists
so an incremental rebuild (`archive.folder_is_current`) can tell "this folder's pages
were built by an OLDER renderer" apart from "the payload and config haven't changed" - a
distinction `source_hash` and `config` alone cannot make. Chosen over a hand-maintained
format counter because a version nobody has to remember to bump cannot be forgotten; it
costs one full rebuild after each release, which is the run an operator would want anyway.
A sixth and seventh top-level key, `tool_results` and `workflows` (ticket 38, 2026-09-08),
list this session's COPIED SIDECAR FILES as `{name, sha256, bytes}`, where `name` is the
path relative to the sidecar directory in POSIX form so the real `pdf-<uuid>/page-NN.jpg`
nesting survives the record. Same argument as `subagents`, one level out: without them a
deleted tool result is undetectable, and 65.4 MB of the live corpus's `tool-results/`
exists in no JSONL at all, so a lost one is lost outright. Both are always present and
`[]` when there are none, for the same "none versus predates the feature" reason (F6).
They are NEW TOP-LEVEL KEYS, never an amendment to the `loss` block: a file that was
copied is not a file that was lost, the same distinction ticket 18 had to draw for
`unrecognised`. What was NOT copied is recorded elsewhere on purpose - in a
`sidecars.json` NOTICE file beside the manifest rather than in the manifest itself,
because the manifest is re-rendered minutes later by `build` or the detached render
child, neither of which can see the source directory, and because roughly 617 hidden
sessions have no manifest at all.

**Entry-type coverage (principal rulings 2026-07-23).** A field census of the live
JSONL format found 13 entry types where the render consumed only `user`/`assistant`.
The model now surfaces the rest, each grouped into its own phase and each an
independent toggle (all default ON): the session TITLE prefers Claude Code's own
`ai-title` over the slug/summary fallback; sub-agent (`isSidechain`) exchanges fold
into a labelled phase; `attachment` entries split into content kinds (rendered) and
machinery kinds (one-line marker); a `system` `local_command` renders as user input,
other subtypes as machinery; a tool result's `toolUseResult` renders stdout/stderr
with an interrupted marker (the Edit patch is left to the tool_use, not repeated);
and bridge-session / queue-operation / last-prompt / agent-name are surfaced verbatim
as informational extras. **AMENDED 2026-08-02 (ticket 18, section 15).** "The model now
surfaces the rest" was a PROMISE, not a fact: a census of all 13,836 stored objects
found eight further entry types and three content-block types that rendered nothing and
incremented nothing, 62,577 entries carrying `loss: 0` beside them. The parser now holds
a NAMED registry of every entry type (`KNOWN_ENTRY_TYPES`, built from per-purpose sets so
a test fence can read it off the source), machinery types render a one-line marker
exactly as `attachment`'s machinery kinds do, `result` renders a sub-agent's returned
work in full, `frame-link` renders as an extra, `image`/`document` blocks name their
media type and size but NEVER their base64, and `custom-title` joins the title sources
ABOVE `ai-title`. Anything the registry does not name renders a marker AND increments the
manifest's `unrecognised` block, which is the durable half: the previous census ran once,
on 2026-07-23, and two of the types it missed had first appeared earlier that month. Turns carry entry timestamps so the emitters show per-turn
elapsed times; phases group by CATEGORY so a sub-agent run, an attachment run, and the
main tool calls fold separately. `message.model` is a header field. The compact
variant stays prose-only and drops all of these. When a
session gains a newer version (section 2), incremental build removes the superseded
version's projection dir (a sanctioned in-projections deletion, R4) so exactly one
browsable dir per session UUID reads as canonical. When a project LABEL changes
(`ccw project rename`), the next incremental build relocates that project's projection
dirs under the new label folder and removes the emptied old one (same sanctioned
projection-space deletion). **Hidden sessions** (warmup / no-summary, `hidden=1`) are
stored and cataloged but NOT rendered by default: `ccw build --include-hidden` or
un-hiding a session renders it on the next build; the tree stays meaningful.
The markdown-to-HTML renderer is in-house stdlib code; its scope is the markdown WE
emit plus the hardening rules from SPEC section 7.

## 7. CLI surface (v1 verbs; argparse, stdlib)

| Verb | Does |
|---|---|
| `ccw hook` | SessionEnd capture from stdin payload (section 4) |
| `ccw sweep` | import anything the hook missed from `~/.claude/projects` (or `--source`); `--since`/`--until` import window (section 15, 2026-08-01); `--dry-run` reports what a real run would import and writes NOTHING; `--ended` saves only sessions that ended without their hook, for a timer through the day (#12822); `--quiet` drops per-item lines but never a failure (section 15, 2026-08-03, ticket 23) |
| `ccw render` | (re)build the 4 files for `--session s:<hash>`; or render an ad-hoc `<path>` outside the store to `--out` (default: a temp dir, path printed), never under `projections/`, never touching the catalog; honors the content flags |
| `ccw build` | rebuild projections from the catalog; incremental by default, `--rebuild` for full, `--include-hidden` for hidden sessions; honors the content flags |
| `ccw migrate` | one-shot import of the legacy archive (section 10) |
| `ccw import` | adopt a FOREIGN transcript tree at `--from DIR`: depth-agnostic walk, `_DELETE` and any other named branch pruned and REPORTED, every session routed through the one capture routine (R9), a sub-agent payload refused by name rather than filed under its parent, a payload with no `sessionId` kept under the reserved `_not-sessions/` home; `--dry-run` rehearses and writes NOTHING, `--quiet` drops per-item lines but never a failure (section 15, 2026-08-04, ticket 25.4) |
| `ccw relocate` | move/rename a project across the external world (section 11) |
| `ccw project` | `list` / `show` / `rename` (label) / `move OLD NEW` (alias) / `merge A B` |
| `ccw share` | build a sanitized static site for chosen sessions (section 9); sessions chosen by hashes OR a `--since`/`--until` window, never both |
| `ccw status` | recent captures, counts, store size, last errors; plus the UNCAPTURED GAP, how many sessions and sub-agents exist in the source tree with no archive folder. Reads catalog + log + the source tree, read-only (widened from "catalog + log only": section 15, 2026-08-03, ticket 23) |
| `ccw doctor` | is capture actually working, and if not since when: `ccw` reachability, whether a capture hook is registered, whether it has EVER fired and when it last did, the uncaptured gap, the effective config, and the last integrity outcome. READ-ONLY by construction and proved so by snapshot, not asserted. Exits non-zero when capture is not working, so it composes into cron and a session-start check (section 15, 2026-08-03, ticket 23) |
| `ccw verify` | re-hash objects against their names; catalog/object cross-check |
| `ccw archive` | build the archive-first tree at `--to DIR`, or `--verify` an existing one; `--zone NAME` overrides `archive_timezone` (section 15, 2026-08-02, ticket 19). `--to` is required and refuses the warehouse itself; `--verify` writes nothing; honors the content flags |
| `ccw holds` | read-only: of the `sha256 TAB path` lines on stdin, print back unchanged those whose source file AND archived copy were both read in full in this call and both hash to the sum. Never asks the catalog or a manifest. Counts on stderr; exit 1 when a file could not be read or a line is malformed, 2 when the archive is not proven or cannot be listed (section 15, 2026-12-25) |
| `ccw reindex` | rebuild `catalog.sqlite` from the archive tree ALONE, which is what makes "the catalog is a disposable index" (section 15, 2026-08-02) a demonstrable property rather than a claim. `--from DIR` (default `archive_root`), `--to DIR` (default the warehouse root, so a rebuild can be proved beside a live one), `--dry-run` rehearses and writes NOTHING. Staged as a tmp FILE and moved with `os.replace` (R2). REFUSES a tree with no session folders. REPORTS what a tree cannot give back: `capture_event` history, superseded versions (a folder is keyed by uuid, so it holds one copy), and every project whose `project.json` is missing or unreadable (section 15, 2026-08-05, ticket 27.1) |
| `ccw version` | version (also `-v`) |
| `ccw intake --at DIR` | on the server: take in each finished batch in DIR's `drop/`, and write the receipt the machine reads back. Counts on stdout, names only in the receipt; exit 0 when every listed file is held |
| `ccw compare --mac DIR --server DIR --at DIR --state DIR` | on the server: compare the two archives after both sweeps, print the night's line and a `phone: ` line with counts only, and keep the count of clean nights in the state folder. Reads both archives, writes neither. Exit 0 for a clean night |
| `ccw send [--all] [--dry-run] [--wait MINUTES]` | send this machine's Claude files to the one server and answer from its receipt (#11540, stage 2; section 15, 2026-12-26). Off until `[send]` names a server. Exit 0 yes, 1 no, 2 off or wrong use, 3 cannot tell. `--after-session` is what a session's end starts |
| `ccw health` | is the server's archive being kept: asked of the server when `[ask]` names one, else of the archive this machine keeps. Its marker and its last nightly sweep decide the exit code; counts inside that sweep are only said (#11540, stage 3; section 15, 2027-01-01) |
| `ccw answer` | on the server: read one question on stdin, answer it in one JSON line on stdout; no argument, a fixed menu (`status`, `health`, `search`, `find`), writes nothing (#11540, stage 3; section 15, 2027-01-01). Exit 0 answered, 2 refused, 3 busy, 4 too late, 5 out of memory, 6 failed |
| v1.1: `ccw search`; v1.2: `ccw mcp` | per BRAINSTORM cut (`ccw import` landed early, 2026-08-04, ticket 25.4: the data it rescues exists in one place and `~/.claude` is scheduled to go) |

Errors print `Error: <msg>` to stderr, exit 1 (SPEC's CLI contract). No default-verb
dispatch; bare `ccw` prints short status + usage; an unknown verb is a usage error;
`-h`/`--help` lists every USER-FACING verb, `-v`/`--version`/`version` print the version.

**Internal verbs (amended 2026-07-24, principal, at the v1 exit review).** The table above
is the user-facing surface. A detached child process re-enters the CLI to do its work, so
the dispatcher also accepts INTERNAL verbs that are deliberately absent from `-h` and from
the table: they are machine-facing, take a serialized payload rather than operands, and
are not a supported way to drive the tool by hand. Re-entering `cli:main` rather than
adding a second module entry point is what keeps R9/F8 satisfied (one implementation; a
wrapper carries no logic). v1 has exactly one: `ccw notify --record <json>`, the detached
notify-only helper that keeps webhook and voice sinks off the capture hook's critical path
(section 12). An internal verb must still be listed HERE when it is added, so "absent from
`-h`" never means "absent from the contract".
Packaging (decided 2026-07-17): distribution `cc-warehouse` on PyPI, import package
`cc_warehouse`, console scripts `ccw` (primary) and `cc-warehouse` (alias to the same
entry).

**Flag surface (slice 13, principal-approved 2026-07-23).** `build` and `render` take
the Group-A content toggles, each a `--x` / `--no-x` pair defaulting ON, mapped onto
the same `[render]` config keys (section 8) so a flag overrides config for one run:
`--subagents`, `--attachments`, `--commands`, `--extras`, `--tool-output`,
`--breadcrumbs`, plus `--reminders {collapse|strip|show}`. Global config-source
switches on every verb: `--no-config` (ignore both config files; defaults + env +
flags only) and `--config PATH` (read one named file instead of the usual two). `share`
adds `--EXPOSED` (section 9). The five v1.1 flag groups (per-file matrix, HTML chrome
defaults, truncation, date-locale, `--since`/`--until`) are DEFINED in the section 15
entry of 2026-08-01: eleven new `[render]` keys, their bijection-derived flags, and
`--since`/`--until` on `share` and `sweep`.

## 8. Configuration

Two config files, key-by-key layering (principal's call, 2026-07-17): the XDG file
`~/.config/cc-warehouse/config.toml` (dotfiles-manageable) is the base; an optional
`<root>/config.toml` inside the warehouse data root overrides it (config travels with
the data when present). Precedence, lowest to highest: built-in defaults -> XDG file
-> data-root file -> `[project.<registry-id>]` sections (same two-file order; keyed by
stable registry ID, never by label: labels are mutable and R3 confines them to
presentation; `ccw project show` prints the ID to use) -> `CCW_*` environment
variables -> CLI flags. Env vars exist for
hook-wrapper ergonomics (the successor of `TRANSCRIPT_*`): `CCW_ROOT`, `CCW_SKIP_HOOK`,
`CCW_VOICE_URL`, `CCW_VOICE_ID`, `CCW_OPEN_FOLDER`, `CCW_WEBHOOKS`. Decided 2026-07-17:
the `CCW_` prefix is locked and the code honors NO legacy `TRANSCRIPT_*` names; the
plugin wrapper switches to the new names on migration day. `--no-config` ignores both
config files (defaults + env + flags only); `--config PATH` reads one named file
instead of the two.

The frozen TOML key map (Phase 2, `[render]` expanded 2026-07-23 with the principal for
the content toggles): top-level `root`; `[notify]` voice_url voice_id open_folder;
`[render]` breadcrumbs reminders_full reminders_compact **subagents attachments commands
extras tool_output** + the 2026-08-01 v1.1 keys: **subagents_compact attachments_compact
commands_compact extras_compact tool_output_compact** (default OFF) **html_width html_font
html_turns details html_dates tool_output_max_chars**; `[share]` redact_patterns;
`[relocate]` roots; `[import]` inbox; `[[notify.webhook]]` name url events template;
`[project.<id>.<table>]` overrides. The full-variant render toggles default ON; the
`_compact` toggles default OFF; chrome defaults are large/small/expanded/closed/local;
the truncation cap defaults off. Desktop notification is ALWAYS on (locked); voice,
open-folder, and webhooks are opt-in. TOML parsing is stdlib `tomllib`.

EXPANDED 2026-08-02 with two more keys, both recorded here because a live config key
absent from this map is exactly the contract-vs-code gap the v1 exit review existed to
catch. `[render] thinking_withheld` (ticket 20): `caption` | `marker` | `off`, default
`caption`, deciding what the projections say about thinking blocks Claude Code left
empty; it takes `--thinking-withheld` under the same bijection as every other render
key (shared rule c). And TOP-LEVEL `archive_timezone` (ticket 19), an IANA zone name
defaulting to `UTC`, which pins the zone the archive folder name is rendered in; it is
top-level rather than `[render]` because it is a property of the WAREHOUSE layout, not
of rendering, and an unknown zone is recorded with the default kept rather than raised,
because load_config runs inside `ccw hook` and a typo must never stop a capture (R5).

## 9. Share: static-site export (v1)

`ccw share <s:hash ...> [--out shares/<name>]`: builds a static site of one or more
sessions (multi-session gets one index page) using the SAME renderer and theme as
personal projections (one renderer, one set of bugs; decided 2026-07-17), running the
**sanitization pass at share time**: config-driven redaction rules (built-ins: home
dir, username, hostname, email; user-defined patterns) applied to COPIES of the
projection files, plus a **redaction report** listing every hit (pattern, file, line,
replacement) so the user verifies before publishing. **Secret-shaped strings** (API
key / token / private-key patterns) are detected but NOT auto-redacted: they ABORT the
share with a findings report (`--allow-findings` overrides), because auto-mangling a
token-shaped string in a conversation ABOUT tokens would corrupt legitimate content. Raw store and personal projections stay full-fidelity.
Share builds IGNORE any personal render overrides: shared compact variants are always
reminder-free and shared full variants always collapse reminders, regardless of config
(a share must never leak `~/.claude` context because of a personal preference). The
fixed share policy DOES show the entry-type content classes (sub-agents, attachments,
commands, extras), same as a personal build (Decision 2 = B, principal 2026-07-23):
redaction recurses the whole decoded payload including embedded attachment content, so
this is a completeness choice, not a redaction gap.

**`--EXPOSED` (principal-approved 2026-07-23; the ONE sanctioned exception to "a share
must never leak").** A deliberately scary ALL-CAPS flag that publishes UNSCRUBBED
content, the only irreversible outward-facing action in the tool. It renders BOTH a
scrubbed and an unscrubbed site into a private temp staging area, prints a per-session
byte-size comparison plus the redaction-hit and secret-finding counts, then gates on a
three-way choice: type the literal word `EXPOSED` to publish the raw site, `S` for
scrubbed-only, anything else aborts. A non-TTY stdin is NEVER consent (it aborts,
nothing written). On the EXPOSED choice BOTH `out/EXPOSED/` and `out/SCRUBBED/` land so
the operator keeps both for comparison; on scrubbed-only just `out/SCRUBBED/`. The
staging lifecycle and the move-into-place live in the share module (R4 delete
authority); the real `--out` is untouched until the operator confirms.

## 10. Migrate (one-shot legacy import, v1)

`ccw migrate <old-archive-root>`: walks the ~7.3k-session legacy archive, imports every
`<uuid>.jsonl` through the standard store routine (hash dedupe collapses the archive's
duplicate copies for free), attributes projects via each JSONL's internal cwd through
the registry, records a migration manifest (per-file: source path, hash, outcome), and
NEVER writes to the source tree. Continue-past-failures with end report. Completion
criteria: every source jsonl accounted for as stored / duplicate-of / failed-with-
reason; `ccw verify` green afterward. Then, as a separate explicit step the user runs,
`ccw migrate --retire <root>` renames the source root to
`_RETIRED_<YYYY-MM>_<original-name>` (e.g. `_RETIRED_2026-08_claude-code-transcripts`;
underscore prefix matches the archive's `_`-dir convention, the date stamps when it
stopped being live). This is the single sanctioned write to the old world, per the
visibly-retired decision.

## 11. Relocate (v1, the riskiest surface; FINDINGS F2/F7/F9 apply doubly)

`ccw relocate <repo-path> [--to <new-path>]` repairs the external world after a repo
move/rename, in the specimen-taught order (SPEC section 10.2): PLAN (enumerate every
edit: registry alias, `~/.claude/projects` encoded dir renames, memory file content
rewrites in markdown AND JSON with JSON-aware editing, PAI-side roots from the
config-driven inventory) -> show the full plan -> BACKUP (copy every file whose CONTENTS
this run rewrites into a timestamped backup dir; containers are moved by same-device
rename, which loses nothing, and a cross-device move is refused outright because R4
sanctions no copy+delete) -> APPLY (atomic per file) -> VERIFY (re-scan: no old-path
references remain in the inventory scope; renamed dirs exist) -> REPORT
(manifest of every change, like the share redaction report). Dry-run is the default;
`--apply` executes. Refuses non-empty targets. Item failure aborts THAT item and
reports; it never falls through to a rename with un-rewritten contents. Two details
inherited from the specimen's migrate script (SPEC 10.2): contents are rewritten BEFORE
containers are renamed, and encoded-dir matching uses the boundary-guarded prefix rule
(the remainder after the prefix must be empty or start with `-`, so `...-foo` never
matches `...-foobar`).

JSON-aware editing rewrites every string in the decoded document, KEYS INCLUDED, because
real project config is keyed BY absolute path; the boundary guard means only a whole path
component is ever replaced (decided 2026-07-19, principal; slice-12 round 2).

The boundary rule is necessary but NOT sufficient (decided 2026-07-19, principal; this
CORRECTS the specimen rule SPEC 10.2 records): the encoding collapses `/`, `_` and `.`
to `-`, so `<repo>/two` and `<repo>-two` encode identically, and the rule alone renames
an unrelated sibling's transcript dir. A hyphen-remainder candidate is renamed only when
PROVEN to belong to the repo (the catalog attributes it to a cwd at or under the repo, or
exactly one real directory encodes to that name and it lies under the repo); an unproven
candidate is skipped and NAMED, and `--claim-ambiguous` is the only way to take it.

Content rewriting of encoded-dir names tracks exactly the directories this run renames,
one literal old->new pair per rename, so a reference is updated when and only when its
directory actually moved. Content rewriting never descends into the warehouse root (a
stored object rewritten in place no longer hashes to its address) nor into
`~/.claude/projects` (captured transcripts are sources, read-only forever); both are
repaired by renaming their containers, never by editing their contents.

## 12. Notifications

`notify` module, all sinks best-effort and non-blocking (specimen posture): desktop
(osascript/notify-send via fire-and-forget Popen, directly from the hook), voice and
webhook POSTs (stdlib urllib, ALWAYS from a detached process, never the hook's
critical path: on every path the hook spawns a tiny detached notify-only helper,
`ccw notify --record`, that sends them; the render child reports only its own
errors, the same way. Amended 2026-11-22 to match the code, by the principal's word,
cc-warehouse-main Q10: A; record #1669), open-folder,
JSONL audit log, and webhook sinks: `[[notify.webhook]]` config entries (name, url,
template, events) POSTed per their `events` list, defaulting to `["ok", "error"]`
(skipped/unchanged silent by default; decided 2026-07-17); Telegram is just a webhook
entry. A failing sink
is logged, never raised (capture must survive notification infrastructure).

## 13. Errors, atomicity, concurrency (global policy)

- One write primitive: `atomic_write(path, bytes)` = tmp in same dir + `os.replace`.
  Everything uses it, with exactly three sanctioned exceptions (FINDINGS F2 blesses
  them): SQLite writing catalog.sqlite through its own transactional machinery; the
  append-only audit log (`logs/capture.jsonl`, O_APPEND single-line writes); and lock
  files created/removed with `O_EXCL` semantics.
- Catalog mutations happen in transactions; the store write precedes the catalog row;
  a crash between them leaves an orphan object that `ccw verify` reports and `sweep`
  re-adopts (safe: objects are content-named).
- Item-level errors: report + skip item, never reclassify (F7). Batch commands always
  end with a per-item failure report (SPEC section 9).
- Locks only where two writers are possible and identity-idempotence is not enough
  (`sweep`, `migrate`, `build --rebuild`): `locks/<op>` via `O_EXCL`, stale after a
  recorded PID dies.
  AMENDED 2026-09-29 (W-20260929-A84, principal ruling "OS-released lock"): `locks/<op>`
  is now a kernel `flock` on that file, held for the operation's life and released by
  the OS the moment the holder dies, however it dies; the file is unlinked while still
  held and exists only while held. No PID is trusted and no age limit applies, so a long
  sweep is never mistaken for a dead one and a reused PID never keeps a dead lock alive.
  The PID mechanism survives only as a labelled fallback where `fcntl` cannot import.
  Every "O_EXCL lock" in sections 1, 13 and 14 (R2, R14) now reads as this lock; the
  create/remove carve-out in R2 covers it unchanged. Locks stay on the local warehouse
  disk, never the share. See section 15, 2026-09-29.

## 14. Enforceable design rules (reviewers reject code against these by number)

- R1 Identity is sha256; no size or path ever decides equality (F1, F4).
  AMENDED 2026-08-02 (archive-first, section 15): sha256 remains the ONLY answer to
  "are these the same bytes". A session UUID answers a DIFFERENT question, "are these
  the same session", and size answers a third, "which of two payloads KNOWN to differ
  is larger". Using UUID or size for either of those is not an R1 breach; using either
  to decide byte-equality still is, and remains the bug F1 exists to prevent.
  SIDECAR FILES (added 2026-09-08, ticket 38, ruling (c) in section 15): a copied
  sidecar file - a tool result, a workflow script - is identified by its own sha256
  like every other file the archive holds. What ruling (c) settles is a different
  question R1 never spoke to: WHICH SESSION FOLDER it belongs in. A sidecar carries no
  `sessionId`, so that answer comes from the transcript sitting beside its directory,
  whose own identity is still decided from content. The directory NAME is a
  source-layout filter, never an identity (F4).
  DOCTOR'S QUICK CHECK (added 2026-09-29, W-20260929-A74, principal ruling): `ccw
  doctor`'s SessionStart desync screen may compare a file's size with the size its
  manifest or catalog recorded, in exactly one named function (`archive._size_matches`,
  pinned by the F1 fence's exemption list). A size DIFFERENCE is reported as a
  mismatch, which is sound; an equal size only means "not checked further here". It
  never answers "are these the same bytes": nothing captures, dedups, skips or
  overwrites on it, and the full sha256 check in `ccw repair` and `ccw archive
  --verify` still owns that question. Accepted cost: a same-size change is caught by
  the daily repair, not at the next session start.
- R2 `atomic_write` is the only write path for files; direct `write_text`/`open("w")`
  on final paths is a rejection (F2). Sanctioned exceptions, closed list: SQLite's own
  catalog writes, the O_APPEND audit log, O_EXCL lock create/remove (section 13).
- R3 All grouping/joins go through project IDs; display labels and paths appear only
  at the presentation edge (F4).
- R4 Warehouse data is delete-free: no deletion primitives against the store, the
  catalog, or capture/import/migrate SOURCES (append/soft-flag only, F9); sources are
  read-only. Deletions are sanctioned ONLY in the projections/shares rebuild module.
  AMENDED 2026-08-02 (archive-first, section 15): once the source JSONL lives INSIDE an
  archive folder, that file is store-class data sitting in the one tree the rebuild
  module is allowed to delete from. The rebuild module may therefore delete only files
  it GENERATED (the markdown, HTML and manifest); the session JSONL is never deletable
  by it, and neither is a folder that still contains one. This is the load-bearing rule
  of the whole redesign: without it, maintenance code can destroy the only copy.
  RESERVED LABELS (amended 2026-08-04, ticket 25.6): a top-level name in
  `build.RESERVED_LABELS` is NOT a project label, and `archive.walk_folders` never
  yields its children as session folders. The set is `locks`, `catalog.sqlite`,
  `_orphaned-subagents` and `_not-sessions`. `_not-sessions/` is the home for payloads
  that ruling (a) says are not sessions and that therefore cannot be given a session
  folder: the 7 workflow journals, and anything `ccw import` rescues without a
  `sessionId`. An unreserved folder here is not cosmetic: the walk would yield its
  children as sessions and `ccw archive --verify` would report every one as malformed.
  External-world writers, closed list: `relocate` apply (after backup, section 11),
  `migrate --retire` (one rename, section 10), lock release (section 13).
- R5 Errors default to the conservative branch: report and leave alone (F7).
- R6 Reads come from the catalog; opening a stored JSONL outside capture/render/
  verify/explicit-rebuild is a rejection (F5).
- R7 Runtime code is stdlib-only; a third-party import is a rejection. Test files may
  import the test framework (pytest) and nothing else third-party.
- R8 Every guarantee word in a string/docstring cites the test that proves it (F6).
- R9 One implementation per behavior; wrappers carry env only (F8).
- R10 Batch operations continue past item failures and end with a named-item report.
- R11 pyright --strict and ruff clean; both are merge gates, not suggestions.
- R12 Timestamps shown to users derive from payload internals, never file mtimes.
- R13 Apply-class confirmation is explicit: an interactive yes or `--yes`. A non-TTY
  stdin without `--yes` aborts having changed nothing (F10).
- R14 Capture is idempotent by identity; any surface where two writers are possible
  and identity-idempotence does not already make the race harmless takes a
  `locks/<op>` O_EXCL lock. Coordination by assumption is a rejection (F3).

## 15. Open decisions carried (deciding here when Phase 2 needs them)

1. Message-level deep-link target file for search hits (speed/tokens/accuracy bake-off
   in v1.1).
2. cc-vantage read interface: read-only ATTACH vs `ccw --json` vs MCP; this repo owns
   the call and publishes it (cc-vantage v0.3 section 16 defers to us).
3. Registry key form shared with cc-vantage (`project.registry_key`).
4. Default redaction rule set details (seed from the specimen's sanitize conventions).
5. Exact `CCW_*` env names + config key map: DECIDED 2026-07-23 (principal). The env
   list is the six names in section 8; the frozen TOML map is section 8, with `[render]`
   expanded to carry the content toggles. No render toggle takes an env var.
6. PyPI name final check: DORMANT 2026-07-24 (principal). The distribution name is
   `cc-warehouse` (confirmed; already in pyproject.toml), but see the DISTRIBUTION POSTURE
   entry below: the project is not being published for now, so nothing waits on a PyPI
   name re-check. Reactivate this item if publication is taken up.
7. Registry backup/export story (the registry is non-derivable live state, section 1):
   likely a `ccw project export` JSON dump; decide by the catalog slice.
8. Shares and highlight.js: DECIDED 2026-07-24 (principal). SHARED pages INLINE the
   vendored highlight.js and make no third-party request; PERSONAL projections keep the
   CDN reference plus its graceful onerror fallback (exporter parity), as this item
   always specified. The deciding argument was PRIVACY rather than self-containment:
   `ccw share` exists so publishing does not leak, and redaction scrubs the CONTENT while
   a CDN `<script>` exposes the READER, announcing their IP and the page URL to a third
   party. Durability seconded it: a published archive keeps working after a pinned CDN
   URL stops resolving. The "bigger files" counterargument was MEASURED and did not
   survive: on a real session `conversation.html` goes 3,157 KB -> 3,275 KB (+3.7%),
   because highlight.js is 118.9 KB against pages that are megabytes. Implemented as a
   `RenderOptions.hljs` mode (`cdn` | `inline` | `off`, default `cdn`), so one renderer
   serves both callers (R9) and the v1.1 `--hljs` flag inherits its meaning from this.
   The asset is vendored at `src/cc_warehouse/vendor/` with its URL, version, sha256 and
   BSD-3-Clause licence recorded; the emitted payload is asserted byte-for-byte against
   that file so a swap cannot drift silently. This is NOT an R7 exception: R7 bans
   third-party PYTHON imports, and this is a static asset copied into an output file.
9. License: DECIDED 2026-07-18 (principal, Phase 2 bootstrap): PolyForm
   Noncommercial 1.0.0 (source-available; supersedes the Apache-2.0 vs MIT
   framing this item originally carried).

Decided during Phase 1 review (recorded, no longer open): Python floor is 3.12+
(assumption stated in-session and unobjected, 2026-07-17; revisit only if an
implementation need argues for 3.13+). Principal-confirmed in the 2026-07-17
preferences round: data root `~/cc-warehouse-data`; projection folder naming
`<label>/<YYYY-MM-DD>_<slug>_s-<hash12>/`; store internals visible in the one root;
config is two-layer with the data-root file overriding the XDG file (section 8).
Grill round, same day: verb set locked as drafted; `CCW_` prefix with no legacy env
names; webhook default events ok+error; shares reuse the personal renderer/theme;
tree follows label renames on incremental build; hidden sessions not rendered by
default; retirement name `_RETIRED_<date>_<name>`; packaging dist/module/scripts
locked with the `cc-warehouse` alias; share secrets block-and-report; capture wired
through BOTH plugin wrapper and settings.json with duplicate-notification
suppression. Slice-01 triage, 2026-07-18 (principal): the delete fence carries a
function-scoped carve-out sanctioning lock-file removal inside store.py's O_EXCL
lock helpers (acquire takeover, release), matching the section 13/R4 closed
lists; lock release performs real removal, not a rename-aside. Slice-12 escalation,
2026-07-19 (principal): relocate refuses a cross-device move outright (os.rename cannot
cross filesystems and R4 sanctions no copy+delete); content-phase atomicity is
pre-flight validation then per-file `atomic_write`, with a content failure halting all
container renames; the rename TOCTOU residual is accepted because stdlib exposes no
RENAME_NOREPLACE, mitigated by a re-check at the point of action plus the locks/relocate
lock; there is deliberately NO automatic undo or resume, the journal and manifest being
an operator record only; backup covers the files whose contents are rewritten, since
containers move by same-device rename; `registry.move_project` also claims the encoded
form of the new path; and `atomic_write` PRESERVES an existing target's mode, because
replacing the inode was silently changing permissions on every rewrite (section 11 and
the section 11 boundary-rule correction record the relocate-specific halves of this).
Slice-13 / entry-type rulings, 2026-07-23 (principal): the render surfaces all 13 JSONL
entry types, each a content class toggle defaulting ON (section 6); the session title
prefers `ai-title` (extends the SPEC 8 title source, does not replace the fallback); the
`[render]` config map is expanded with subagents/attachments/commands/extras/tool_output
(section 8), each settable as a flag, a config key, and a per-project override, with a
flag overriding config for one run; `--no-config` and `--config PATH` are added; shares
show the new content classes (Decision 2 = B); and `--EXPOSED` is the one sanctioned
unscrubbed-publish path, gated by a scrubbed-vs-exposed comparison plus a typed
confirmation with a non-TTY abort (section 9).

**v1 EXIT REVIEW HELD AND CLOSED, 2026-07-24 (principal).** Every slice in the section 16
build order is DONE and carries its milestone tag (slice-01..13 including 12a and 12b,
14 tags); gates ruff clean, pyright strict 0, whole suite green; zero stubs. The review
found two contract-vs-code gaps that no DONE annotation, milestone tag or green test could
have surfaced, because the oracle suite was written from the tickets, the tickets from the
slice list, and the slice list enumerated neither surface. Both were ruled and closed in
the review:
(1) `ccw project` was implemented 1-of-5 against the section 7 table. Ruled: build all
four missing subcommands NOW rather than deferring `move`/`merge` to v1.1. This was not
cosmetic - section 8 keys per-project config on `[project.<registry-id>]` and names
`ccw project show` as the way to obtain that id, so the per-project override feature
shipped in slice 13 had no documented way to be used. Closed by commit b32b235.
(2) The dispatcher accepted an undocumented `ccw notify --record <json>`, making section
7's "lists every verb" false. Ruled: sanction INTERNAL verbs in section 7, keep them out
of `-h`, and require each to be listed in section 7 when added. Closed by commit 61a7d62.
Standing lesson recorded so it is not relearned: SLICE COMPLETENESS IS NOT CONTRACT
COMPLETENESS. A green suite proves the code matches the tests; only reading the contract
against the code proves the tests cover the contract.
Left open by this review and CLOSED the same day, each by its own principal ruling:
item 8 (`--hljs`), and the `--theme` question below. STILL OPEN: items 6 (PyPI name
re-check) and 7 (registry backup/export story), both pre-release rather than pre-v1, and
the v1.1 flag groups named in section 7.

**`--theme`: DECIDED 2026-07-24 (principal). Dark-only stands; no flag is added.** This
was never a section 15 item; it entered as a "product theme-neutrality decision" in the
flag-surface plan, on a PREMISE THAT WAS FALSE. A census of render.py found no
`color-scheme` declaration and no `prefers-color-scheme` media query anywhere: the page
hard-codes a dark Catppuccin-derived palette, and SPEC section 7 had already DROPPED the
specimen's dark/light localStorage toggle in favour of "the exporter's Catppuccin-derived
single-page look". So the verdict existed; the question only looked open because the
neutrality premise was wrong. Confirming it rather than reversing it: SPEC 7's drop is
explicit and reasoned, exporter parity is a stated value, and nothing is broken.
RECORDED AS A NAMED v1.1 CANDIDATE, not dropped: honouring the READER's OS setting via
`prefers-color-scheme` (no toggle, no stored state, so it would not reverse SPEC 7's drop
of the toggle). The justification is the one that decided item 8 the same day - shares are
read by other people, so product decisions are made for the reader rather than for the
operator's own display preference. It is v1.1 rather than v1 because it needs a light
palette designed and, more importantly, the hand-mapped highlight.js token colours
re-verified for contrast on a light background; that is design work, not plumbing, since
the CSS already routes everything through `:root` custom properties.

**DISTRIBUTION POSTURE: publication DEFERRED, 2026-07-24 (principal).** The project is NOT
being published for now ("at least not now"). This SUPERSEDES the framing in the locked
foundations that this document and BRAINSTORM carry - BRAINSTORM's "Public from day one:
PyPI + git-URL distribution" (line 27) and its rejected-item note "publishing is the plan"
(line 94), this section's restated foundation "PyPI + git distribution" (section, top),
and SPEC section 11's "PyPI publishing IS planned". Those lines are left as the record of
what was true in July 2026; this dated entry is the current posture, exactly as item 9's
license decision superseded its own earlier Apache-vs-MIT framing without rewriting it.
The distribution name stays `cc-warehouse` and the console scripts stay `ccw` /
`cc-warehouse` (packaging is unchanged and still valid for a git-URL install); only the
act of publishing to PyPI is deferred. Item 6 above is DORMANT as a consequence. The
wording is deliberately neutral between "deferred" and "abandoned": the principal said
"at least not now", and only the principal settles which. Reactivating publication
reactivates item 6 and this posture is re-decided here with a new dated line.

**v1.1 FLAG GROUPS: DEFINED, 2026-08-01 (principal, 17-decision planning interview).** The
five groups section 7 names (per-file matrix, HTML chrome defaults, truncation,
date-locale, `--since`/`--until`) were labels without definitions: none is a specimen
port (the specimen's whole flag surface is output / repo / gist / json / open / limit /
token / org-uuid / source / include-agents / dry-run / quiet), and the slice-13 plan that
coined the names was never written into the repo. This entry defines all five. Section
7's flag paragraph and verb table, section 8's key map and section 16's build order are
amended the same day; BRAINSTORM and SPEC are untouched (all four files stay mandatory).

Shared rules, all groups: (a) config keys are FLAT in `[render]`, layering key-by-key
under the existing one-level merge; no nested sub-tables (a sub-table replaces wholesale
at level two, silently breaking section 8's key-by-key promise, or forces a rewrite of
tested layering code). (b) An UNSUFFIXED content key or flag keeps its v1 meaning, the
full variants; `_compact` keys are the only door into compact. Purely additive: an empty
config renders byte-identical output before and after v1.1. (c) Flag spelling is a
mechanical bijection, flag = key with dashes (`--subagents-compact`,
`--tool-output-max-chars`); help text may group flags for readability, never respell
them. (d) Chrome keys are page-level and variant-agnostic; the unsuffixed-means-full
rule governs CONTENT toggles only.

**1) Per-file matrix** (truer name: per-VARIANT matrix). The five Group-A content
toggles become settable per variant. Compact's hard-coded drops (render.py
`_compact_policy`) become its DEFAULTS, changeable by five new keys: `subagents_compact`,
`attachments_compact`, `commands_compact`, `extras_compact`, `tool_output_compact` (all
default OFF), generalizing the shape `reminders_compact` already has. Full CLI parity
ships with it: `--x-compact` / `--no-x-compact` pairs plus `--reminders-compact VALUE`
(principal's call over a config-only cut). Defaults stated as contract for the first
time: full = all five ON (the 2026-07-23 ruling restated), compact = all five OFF.
NON-SCOPE: thinking has no key on either variant; BRAINSTORM locks thinking ON in full
variants and compact keeps it welded OFF; a thinking toggle would be its own future
proposal.
NARROWED 2026-08-02 (principal, ticket 20). What was frozen is that there is no toggle
for WHETHER THINKING RENDERS: it stays ON in full variants and welded OFF in compact,
unchanged and still not negotiable. The line as written also banned any key whose NAME
contains "thinking", and the oracle fence enforcing it
(`test_no_thinking_key_exists_on_either_variant`) read the letter rather than the
decision. `thinking_withheld` is not a thinking toggle: real thinking renders exactly as
before at every one of its positions, and it governs only how a block whose text NEVER
ARRIVED is reported (ticket 20; the text stopped reaching the JSONL upstream at Claude
Code v2.1.69). The alternative offered and REJECTED was renaming the key to dodge the
substring, which would have bought a five-minute ship at the price of a fence anyone
could defeat by choosing a synonym, and a key named less accurately than the thing it
does. The fence is narrowed to the decision, not deleted: a key that would turn thinking
rendering on or off is still a rejection.

**2) HTML chrome defaults.** The four initial states the page already models become
config defaults; every chrome element remains (exporter parity), only starting positions
move: `html_width` small|medium|large (today large), `html_font` small|medium|large
(today small), `html_turns` expanded|collapsed (today expanded), `details` closed|open
(today closed). `details` is deliberately unprefixed: initial `<details>` state is
emitted markup and reaches the markdown files too, the one knob of the four that is not
HTML-only, named honestly. Values are words, not the DOM's s/m/l letters (config is a
human surface). LocalStorage interplay: config sets the fallback a fresh browser sees; a
reader's own clicks win thereafter. REFUSED: visibility knobs (hiding toolbar / copy
buttons / position indicator) - exporter-parity divergence with no named consumer;
recorded so it is proposed someday, not drifted into. The `prefers-color-scheme`
candidate stays a SEPARATE entry (2026-07-24, above): share-facing design work, not
chrome plumbing.

**3) Truncation.** Opt-in, projection-only cap on rendered tool-result blocks:
`tool_output_max_chars` (absent or 0 = off, the default; positive = per-block char cap).
Characters because the renderer's native unit is decoded str, the archetypal offender is
a single-line blob that a line cap would miss, and a KB cap means different amounts per
alphabet. The cut lands at the last line boundary at or below the cap. Loss is never
silent (F6): an in-page marker states what was omitted AND that the stored session is
complete; the manifest `loss` key set grows to skipped_lines + truncated_blocks +
truncated_chars. The cap applies wherever a tool-result block renders (full by default;
compact if the matrix opened it). One cap, variant-agnostic. Store, sources, catalog:
untouched by construction.

**4) Date-locale.** Client-side display, no baked dates: markup keeps the raw ISO stamp,
so bytes stay deterministic forever - the incremental build's byte-compare and the
"unchanged session re-projects to the same bytes" invariant survive untouched, where a
baked local time would rewrite the warehouse on every timezone or DST change. A small JS
pass shows each timestamp in the READER's local time and locale, on session pages and
indexes alike; hover keeps the ISO stamp; markdown files stay ISO (the machine-adjacent
projection keeps the audit form). One chrome-family key: `html_dates` local|iso, default
local. Third consecutive product decision on the reader-respect principle (hljs,
prefers-color-scheme, now this).

**5) `--since` / `--until`.** On `ccw share` (a window as an alternative selector to
hashes; the two modes are MUTUALLY EXCLUSIVE, mixing is a usage error; union is addable
later, additively) and `ccw sweep` (an import window; additive and re-runnable, nothing
lost by narrowing). A session matches on its R12 date, the payload-internal FIRST
timestamp, the same one every listing presents. Bare dates are the OPERATOR'S LOCAL
calendar days, inclusive both ends (principal's call over UTC-day string-compare:
wall-clock intent wins); naive datetimes read as local, offset-carrying ones literal;
one-sided windows are valid; since after until is a usage error; no relative forms in
v1.1. CONSEQUENCE, stated once: folders slice UTC days (build.py `first_ts[:10]`), so a
morning session can match a date its folder name does not show.
AMENDED 2026-08-03 (slice 19g): this described the PROJECTION tree, which archive-first
retires. Archive and share folders slice the `archive_timezone` day instead, so with the
zone set to the operator's own the disagreement above largely DISAPPEARS - the folder day
and the typed local day agree. It survives only where the configured zone differs from the
typed date's zone, and the default is UTC, which is exactly the case the locked window test
still pins. The wart this consequence recorded was fixed by the redesign rather than by
being designed away. NAMED CANDIDATE, not
designed here: re-filing the projection tree under local days (rebuild-module
territory). REFUSED: the pair on `ccw build` - a windowed build either deletes
out-of-window projections (R4) or emits an index that silently omits sessions; no
consumer justifies designing around that hazard. `ccw status` adds nothing (it IS a
recency view). `ccw import` (v1.1 proper) adopts this definition when it lands.

**ARCHIVE-FIRST LAYOUT: DECIDED, 2026-08-02 (principal, working session).** The
product is a READABLE ARCHIVE, not a forensic one. The deliverable is the projected
folder tree: it gets backed up, it outlives `~/.claude`, and different consumers take
the markdown, the HTML or the raw JSONL from it. Everything below follows from that one
sentence, and each was measured against the live 13,836-session corpus before deciding.

FOLDER NAME. `<root>/<project>/<YYYYMMDD-HHMMSS><offset>_<session-uuid>/`, e.g.
`20260507-134745+1000_006b0875-8f20-4ae1-9d62-ac38ab4af8bf`. Local wall time in a zone
PINNED IN CONFIG (`archive_timezone`, e.g. Australia/Melbourne), never read from the
machine clock: converting a fixed UTC instant to a NAMED zone is deterministic, so the
same session yields the same folder name on any machine forever, which reading `TZ`
would not. The offset is carried because Melbourne's moves (+1100 AEDT / +1000 AEST),
and without it a folder name is ambiguous once the tooling is gone. Sorts correctly by
name; the UUID makes it greppable.

SLUG: DROPPED. Measured: 13,549 of 13,836 sessions (97.9%) have no slug at all, so
almost every folder was already named `<date>_session_<hash>`. The 2% that exist read
like `tax-bhencho-spicy-lerdorf` - a prompt fragment plus a random word pair. It cost
length and delivered nothing.

KEYED ON THE SESSION START (`first_ts`), overriding the principal's stated instinct to
follow "whatever Claude Code defaults to" - it defaults to nothing, since its files are
named `<uuid>.jsonl` with no date, and its mtime is a filesystem artefact, not payload
data (R12). START wins because a start-keyed name is IMMUTABLE: an end-keyed one is
only final when the session is truly dead, so a session already backed up could sprout
a second folder later. For a tree that gets archived, that is the worse failure.

VERSIONING: DROPPED, and the evidence is unusually clean. Across 15,466 source files
there are 172 duplicate-UUID cases; 171 are byte-identical copies and the remaining one
is not a session at all (workflow `journal.jsonl` files sharing a stem). NOT ONE genuine
two-version session exists in the corpus. On re-capture the larger payload replaces the
smaller IN PLACE, and a refusal (new payload smaller) is recorded in `manifest.json`
rather than being silent. This honours the principal's stated preference - minimise
duplication, but not as a hard line - without a second folder.

`objects/` RETIRED. With a real JSONL in every archive folder, the content-addressed
store becomes a second copy of what already ships. It was also earning nothing: 0
supersede links and 13,829 distinct UUIDs across 13,836 rows, so it had deduplicated
nothing. The `projections/` level is dropped with it: `<root>/<project>/<session>/`.
Reserve `locks` and `catalog.sqlite` as project names so the flattened root cannot
collide.

CATALOG: DEMOTED TO A DISPOSABLE INDEX. Project LABELS survive without it, because the
label IS the parent folder name. What does not survive is `project_alias` (121 rows,
~1.9 encoded paths per project), which maps the paths Claude Code used to the name the
operator chose; losing it splits a renamed project in two on the next capture. A small
`project.json` per project folder carries label plus known paths, after which the
archive is genuinely self-describing and the catalog can be deleted and rebuilt by a
rescan.

REJECTED, recorded so they are not re-proposed: HARDLINKING the store object into each
archive folder (elegant and free - verified same-inode, zero extra bytes - but it makes
the deliverable depend on a vault that may not be shipped); NAMING ARCHIVE FILES BY
HASH (the principal's ruling: a hash filename adds nothing for a human and only
confuses); END-KEYED folders allowing two folders per UUID (loses the immutable-name
property above); and GZIPPING payloads (a measured 69% saving, but the file stops being
readable in place, which is the opposite of the goal).

CONSEQUENCES for section 14: R1 and R4 are amended above. R4's amendment is the
load-bearing one - the rebuild module may delete only what it GENERATED.

THE THREE OPEN ITEMS WERE CLOSED THE SAME DAY (principal):

(a) WHAT COUNTS AS A SESSION. Two questions were being conflated and are now answered
separately. "Is this a Claude Code session file at all?" is answered by the presence of
a `sessionId` anywhere in the payload; measured across all 14,066 non-agent source
files, that test skips EXACTLY the 7 workflow journals and nothing else. "Does this
session have anything worth reading?" is a different question, already answered by the
existing hidden flag. The principal first chose a single semantic rule ("skip anything
with no conversation"), and it was re-measured before being written down: it would also
have skipped 139 UUID-named sessions that carry only machinery entries, silently
superseding the locked stored-but-hidden decision. RULED after that measurement: junk is
filtered by the sessionId test; the 139 conversation-free sessions are ARCHIVED (their
JSONL is kept) but get no markdown or HTML, which is exactly today's hidden behaviour.
Recorded because it is the second time this week a rule was measured before adoption and
turned out to reach further than intended.

(b) `ccw verify` BECOMES AN ARCHIVE INTEGRITY CHECK. Per folder: the JSONL still matches
the `source_hash` already recorded in its manifest, all five files are present, and the
folder name agrees with the payload's own UUID and start time. It verifies the thing
actually shipped and needs no vault to exist.

(c) `ccw share` KEEPS THE SAME LAYOUT, continuing to call the one shared
directory-naming function it already uses. One implementation (R9); a shared bundle
looks exactly like the archive it came from.

MIGRATION ORDER, unchanged and not negotiable: read from `objects/`, NOT from
`~/.claude/projects`. Four stored objects have no surviving source, and reversing the
order loses them permanently.

**REAL-DATA ENTRY-TYPE COVERAGE: DECIDED, 2026-08-02 (principal), ticket 18.** A census
of all 13,836 stored objects found eight entry types and three content-block types that
rendered NOTHING and incremented NO counter: 62,577 entries dropped with `loss: 0`
recorded beside them, which is silent loss by F6's own definition and a gap against
section 6's "the model now surfaces the rest". FOUR OPTIONS were put up and option 4
taken: classified markers PLUS a new top-level manifest key.

WHY NOT A NEW `loss` KEY (the ticket's own proposal, rejected). Once an entry renders a
marker it is not lost, so counting it as loss is the guarantee drift F6 bans, pointed the
other way. `unrecognised` is therefore a SEPARATE top-level key and the frozen `loss` set
stays at four, avoiding a third amendment in two days.

WHY NOT A BLANKET MARKER FOR EVERYTHING (the ticket's recommendation, also rejected). The
ticket was written without sampling the types. Sampling changed the answer: `result`
carries a sub-agent's returned work, mean 2,234 bytes and max 6,908 across 173 entries, so
a one-line marker would have closed a silent-loss bug by opening a quieter one. Machinery
gets a marker; content gets a block. `custom-title` joins the title sources ABOVE
`ai-title` on the same argument, a name a person chose over a name a model generated.

THE DURABLE HALF is the `unrecognised` counter plus an AST fence that reads the parser's
named type sets off its own source. The ROOT CAUSE is not the eleven types; it is that the
prior census ran once, on 2026-07-23, while `frame-link` first appeared 2026-07-03 and
`file-history-delta` 2026-07-14. A one-time census of a living format goes stale by
construction, so the product now reports the drift itself.

MEASURED CONSEQUENCES, all read-only against the corpus: 0 unrecognised entries across
13,836 objects, so the registry covers today's data completely; 26 sessions change title,
not the 910 the raw `custom-title` entry count suggests, because a rename appends an
entry; the compact variants do not move at all, because machinery is already excluded
there by policy; and `tests/golden/matrix-anchor` holds byte for byte, which is the proof
the change is additive.

CARRIED, NOT DECIDED **[SUPERSEDED the same day by the ticket 20 entry below, which
DECIDED it; kept because the supersession is itself the useful record, and a reader
reaching this paragraph first would otherwise learn something false]**: 41,458 of 43,060
`thinking` blocks in the corpus arrive with
`thinking: ""` and their content in an opaque `signature` blob (encrypted extended
thinking). They render nothing and count nothing today, which is the same F6 class one
level below the dispatch, inside a NAMED branch. Surfacing them is a further visible
change of 41,458 markers and therefore its own ruling.

PROVENANCE, established 2026-08-02 against the corpus and the public record, and recorded
because the obvious reading of the data is the wrong one. This is a MODEL property, not a
date property. Every `claude-opus-4-7`, `claude-opus-4-8`, `claude-opus-5`,
`claude-fable-5` and `claude-sonnet-5` block in the corpus is empty and always was: 0 of
25,470 opus-4-8 blocks carry text, across both eras. All 1,602 readable blocks come from
just two models, `claude-haiku-4-5-20251001` (1,391) and `claude-sonnet-4-6` (211).
Upstream, `anthropics/claude-code` issue 30958 (opened 2026-03-05, still open, no
maintainer response) names v2.1.69 as where thinking text stopped reaching the JSONL, with
v2.1.68 the last working release; issue 32810 (opened 2026-03-10, closed as not planned)
reports the same against v2.1.72. Both predate this warehouse, whose first capture is
2026-05-01, so the change itself is not observable here, only its result. What IS
observable is the tail closing: haiku-4-5 wrote text on every one of its blocks up to
2026-07-01 under CLI 2.1.197 and none from 2026-07-02 under 2.1.198 onward, 22 consecutive
versions and 21,670 blocks with zero. CAUSE UNPROVEN: CLI version and date are confounded
on an auto-updating machine and no pre-2.1.198 version appears after the boundary to break
the tie. Circumstantial only, 2.1.198 shipped 2026-07-01 carrying both "subagents and
context compaction now inherit the session's extended thinking configuration" and the
Explore agent moving off haiku. Neither change was ever documented as affecting transcript
storage.

CONSEQUENCE for the pending ruling: a marker saying "thinking omitted" would be honest,
but a marker implying the text was ever available for an Opus session would not. For 96%
of this corpus there is nothing that was lost at capture time; there is something that
never arrived.

**DECIDED 2026-08-02 (principal), ticket 20, option 4 of four.** The count folds into the
phase caption the transcript ALREADY prints, so the default adds no lines where the phase
also renders something, plus a top-level `withheld` manifest block so the question is
answerable across 13,836 sessions without opening a transcript. REJECTED: a marker per
block (41,458 near-identical lines, clustered, failing the "well structured" half of the
principal's own requirement); a manifest counter alone (invisible where it happened); and
leaving it (a named F6 hole left open deliberately).

PLUS, ruled in the same breath: the operator gets a CLI argument to OVERRULE the default,
so the rejected options become runtime positions rather than closed doors. Key
`[render] thinking_withheld`, flag `--thinking-withheld`, three positions
`caption|marker|off`, default `caption` (the 2026-08-01 bijection, shared rule c).

HONEST COST, found by a test rather than by reasoning: "no new lines" holds when the
phase also contains something that renders, which is the common case. A phase containing
NOTHING but withheld thinking has no existing header to join, so it costs ONE breadcrumb
line. Suppressing that instead would put the fact back in the dark, which is what this
ticket exists to stop. The oracle suite pins both cases separately rather than gloss the
exception.

NON-SCOPE, withdrawn on reflection after being offered: splitting `narration` (1,397
blocks) from `thinking`. Reading that label means PARSING THE SIGNATURE, a field
Anthropic documents as opaque. Building visible product behaviour on an undocumented
internal encoding would break silently the first time it changed, which is the overclaim
class this project bans. The observation is recorded; the dependency is not built.

CARRIED to ticket 19: the signature blobs total 218,406,832 characters, about 14% of the
1.5 GB store, and under archive-first they ship inside every session folder as unreadable
payload. That is a storage decision and belongs to its own round.

**LONE SURROGATES: DECIDED, 2026-08-01 (principal), found on real data.** The first
`ccw build` at scale (13,608 sessions) failed on 9 of them with `UnicodeEncodeError:
surrogates not allowed`; a census found 11 of 13,836 stored objects affected. The cause
is upstream: Claude Code truncates a field mid-emoji and leaves the HIGH half of a
surrogate pair, which `json.loads` decodes into a legal Python str that has no utf-8
encoding at all, so the render succeeds and the WRITE fails. RULED: replace each lone
surrogate with U+FFFD, the character the standard defines for exactly this, and COUNT it
into the manifest `loss` block as `unencodable_chars` (section 6 amended accordingly).
REJECTED: `errors="surrogatepass"`, which preserves the bits but emits files that are not
valid utf-8; and replacing silently, which is F6 by definition. The reasoning for
replacement over preservation is that the character was ALREADY destroyed upstream, so
this chooses how to represent something broken rather than discarding something whole. The
store is untouched by construction: the original bytes, escape and all, stay recoverable.
The scrub walks the DECODED object, never the raw text, so a well-formed astral character
- which arrives as a proper surrogate PAIR and decodes to one legal character - is never
touched. Batch behaviour needed no change: R10 already reported each failed item by name
and carried on, which is how the 9 were found at all.

Build order: four slices, render-first - 14 matrix, 15 chrome + date-locale (one key
family, one JS file), 16 truncation (the manifest amendment rides alone in the smallest
slice), 17 window. Contract amendments land first; each slice runs the standard loop,
oracle tests first.

**`ccw doctor`, AND WHY IT IS A VERB: DECIDED 2026-08-03 (principal), ticket 23.**
Section 7 gains one verb and two amended rows. The amendment is recorded because
section 7 is the locked list and the 2026-07-24 exit review ruled that every verb,
internal ones included, must be listed there when added.

THE FAILURE THAT ARGUES FOR IT. Capture stopped on 2026-07-24 and nobody found out
for ten days. Every link an operator would check looked healthy: the plugin was
enabled, its cached files were byte-identical to their repo copies, and the CLI it
delegated to existed and still exposed the verb being called. The break was one layer
below all of that, `uv tool run` resolving a DIFFERENT package of the same name from
PyPI, and the wrapper discarded the non-zero exit with `check=False`.

NOTHING IN THE PRODUCT COULD HAVE SAID SO, and that is the design point. `ccw status`
reads the catalog, so a hook that never runs writes no row and raises no error;
silence is indistinguishable from idleness. The question "is the machinery working"
had no owner.

THREE OPTIONS were put up and option 1 taken. REJECTED: folding it into `ccw status`
as flags, because `status` answers "what is in the warehouse" and `doctor` answers "is
the machinery working", and conflating them reproduces the exact confusion that let
ten days pass; it would also have widened `status`'s contract row anyway, paying the
same cost for a muddier result. REJECTED: an internal verb absent from `-h`, which
hides the one command whose entire purpose is to be found when something is wrong.

`status` IS widened regardless, deliberately and narrowly: its row said "reads catalog
+ log only", and the uncaptured-gap figure needs the source tree too. Read-only, and
the number is one an operator asked for three times in a single day and had to get
from a throwaway script each time.

ORDERING, recorded because it is the unusual part: ticket 23 runs BEFORE the ticket
that fixes capture. Fixing first and asserting success is what produced the ten days;
building the instrument first makes ticket 24's exit condition a command rather than a
belief. `doctor` must therefore be READ-ONLY BY CONSTRUCTION and proved so by
snapshotting the tree, since exit 0 plus output is not evidence that nothing happened
(2026-08-01, `ccw sweep -h`).

`--dry-run` on sweep lands in the same ticket for the same reason: the first real
sweep after this processes about 1,857 payloads into a tree that is about to become
the only copy, and the same 2026-08-01 incident showed a sweep can run when nobody
intended it to. `--quiet` is a precondition for scheduling it, since a chatty cron job
is one whose output nobody reads.

**2026-08-04, ticket 25.4: `ccw import` is a NEW VERB, not an extension of `migrate`
(principal).** Section 7 already listed `ccw import` under the v1.1 cut and
`config.py` already reserved an `[import] inbox` key, so the verb was anticipated
rather than invented. Extending `migrate` was the alternative and was rejected: it is
"one-shot import of THE legacy archive" and would have become two tools wearing one
name. The verb is pulled FORWARD out of v1.1 because what it rescues (4,754 sessions,
392.2 MiB, dated 2026-02-14 to 2026-07-03) exists in neither `~/.claude` nor the
archive, and `~/.claude` is scheduled to be wiped.

WHAT THE DESIGN OWES TO MEASUREMENT rather than to reasoning, censused over ALL 4,754
payloads on 2026-08-04 (not a sample, which is the point):

- 0 are sub-agent transcripts. The hazard was real and is the reason import REFUSES a
  sub-agent by name instead of routing it: `capture` archives unconditionally with no
  `is_subagent` guard, so the session path would file one under its PARENT'S uuid and
  let replace-if-larger overwrite the parent's transcript. `migrate` has no such guard.
  With zero to rescue, a refusal that reports beats a rescue route nothing exercises.
- 0 fail to parse. The ticket called this "the largest unknown on the track"; it is not.
- 0 uuids exist ONLY inside the `_DELETE/` quarantine, so pruning that branch loses
  nothing. The prune is REPORTED, because a silent skip and a silent failure look the
  same from outside.
- exactly 2 carry no `sessionId`, and both are CURSOR transcripts (`{"role":..}` with
  no `type` key, no timestamp). Ruling (a) already decides them: not sessions, so the
  reserved home, not a session folder. Given a session folder they would BOTH compute
  `undated_session/session.jsonl` and the larger would silently displace the smaller.

The walk is `migrate.walk_jsonl`, promoted from private and given a `skip_dirs`
argument that prunes `dirnames` in place; the read-only catalog probe is
`sweep.cataloged_hashes_readonly`, promoted for the same reason. Neither is
reimplemented (R9). The real tree is NOT the uniform `<project>/<uuid>/` the ticket
assumed (sessions sit at depths 1 through 4 across 71 branches), and the existing walk
was already depth-agnostic, so no new walker was needed.

**2026-08-04, ticket 29 mechanism 2: THE PAYLOAD THAT RENDERS IS THE ONE THAT
SURVIVED.** `archive.write_session_folder` refused to shrink a folder's JSONL when
handed a smaller payload and then wrote all five generated files FROM THE PAYLOAD
IT HAD JUST REFUSED, leaving the folder's two halves describing different
sessions. `ccw archive --verify` reports that as "JSONL does not match manifest
source_hash". Both `build._mirror` and `ccw archive --to` route through this
function, so it was never specific to one verb, and which payload a folder READ
AS came down to insertion order.

It was found by RUNNING the thing, not by reading it: the ticket 25.5 rehearsal
imported the real legacy tree into a throwaway root and reported 7,671 stored, 0
failed, exit 0. Every signal said success. Verifying the RESULT found the folder.

The fix renders from the payload on disk and re-derives `hidden` from it, so a
truncated re-capture cannot decide whether the full session gets markdown.

REJECTED, and recorded because it is the obvious move: SKIPPING THE RENDER on
refusal. The locked oracle test
`test_a_smaller_payload_is_refused_and_the_refusal_is_recorded` protects "a
truncated re-capture must not be able to shrink the archive WITHOUT SAYING SO IN
THE MANIFEST", and the manifest is one of the five files a skip would stop
writing. That fence's letter and its decision AGREE, so it was not a candidate
for narrowing; it passes unchanged.

STILL OPEN (ticket 29 mechanism 1): `catalog.add_session` points each new row's
`supersedes` at the previous latest, so the newest INSERT is never superseded and
`build._heads` picks it. A late-imported older copy therefore becomes the catalog
head even when its own last timestamp is earlier. Harmless for the archive folder
now, and still wrong for every catalog-driven surface.

**2026-08-18, ticket 30: INCREMENTAL ARCHIVE REBUILD.** A weekly `ccw archive`
run redid every session's five files unconditionally - measured on this
machine's real archive: 20779 folders, ~40 minutes, ~90% CPU, every run,
regardless of how few sessions had actually changed. `_migrate_locked` walked
every catalog row with no cursor and no "only what changed since last time".

Fixed with one predicate, `archive.folder_is_current`, checked at two call
sites (`_migrate_locked`, before `store.get()` is even called, and
`write_session_folder` itself, covering the mirror/capture paths for free) so
there is one implementation of "would rebuilding this folder change anything",
not two. `ccw archive --rebuild` is the escape hatch, mirroring `ccw build
--rebuild`.

Skipping the RENDER, not just the write (which is what `ccw build`'s existing
`_write_if_changed` does, after a full byte-compare), is a strictly stronger
claim and opened two failure modes a byte-compare would have caught for free:

- A renderer upgrade must still reach every folder eventually. Closed by adding
  `renderer_version` to the manifest (section 6 above) rather than requiring an
  operator to remember `--rebuild` after every release.
- A sub-agent captured after its parent's last render must still force a
  rebuild, or the parent's `subagents` list goes stale and a later deletion
  becomes undetectable by `ccw archive --verify`. Closed by including
  `subagent_records(directory)` in the check. Measured before the fix: the
  weekly full rebuild was the ONLY thing keeping the real archive's 300
  sub-agent-bearing folders at 0 stale.

A THIRD failure mode was found by running the oracle suite, not by reasoning
about the design: the skip-check as first written trusted `manifest.json`
alone, and `tests/test_keep_projections.py::
test_build_still_refreshes_the_archive_when_projections_are_off` (which
deletes `transcript.md` and expects `ccw build --rebuild` to restore it)
regressed, because the manifest - the one file the test had NOT deleted -
still looked current. Fixed by requiring all five `GENERATED_NAMES` files to
be present before the manifest is even opened.

The proposal's one open question - could an interrupted run leave a manifest
that reads "current" beside stale pages - was answered by reading the code
rather than by adding a new mechanism: `build.iter_projection_files` already
yields `manifest.json` LAST, so a kill mid-write can only leave fresh pages
beside an OLD manifest, which fails the hash check and forces a rebuild. That
ordering is now a pinned invariant (`test_manifest_is_yielded_last`,
`tests/test_archive_incremental.py`), not incidental.

**2026-08-20, ticket 31.2: THE SAME DISEASE, A THIRD TIME, IN `build.build()`.**
`ccw sweep` calls `build.build()` at the end of every run that captures
anything (basically daily), and `build.build()` unconditionally read every
catalog head from the store to decide what changed - ticket 28.20 measured
~6 minutes of pure CPU for that alone on a 14,246-session corpus, stacked on
top of sweep's own 34-44 minute file walk. Found while investigating one
real session whose save half-completed during this exact daily window
(`contract/PROPOSALS/daily-sweep-full-corpus-cost.md`).

A first attempt (guard the whole `build.build()` call on `keep_projections`)
was caught and retracted BEFORE any code shipped: `build()`'s `_mirror()` call
is what renders a swept session's ARCHIVE pages, unconditionally, independent
of `keep_projections` - it is the only renderer a swept session ever gets,
since sweep never spawns a per-session detached render child (see
`tests/test_sweep_projects.py`). Skipping `build()` entirely would have turned
every safety-net capture into a folder with a saved JSONL and no readable
pages - deterministically reproducing, for every swept session, the exact
defect the investigation started from.

Fixed by extending ticket 30's own pattern to a SECOND axis. `archive.
folder_is_current` was split into a shared core (`archive._current_manifest`)
plus two public answers over that core: `folder_is_current` (unchanged
signature and behavior - archive folders, which can carry sub-agents) and the
new `archive.pages_are_current` (the old `projections/` tree, which never
can: `write_subagent` only ever writes under `archive_root`, so a projection
manifest has no `subagents` key and `folder_is_current` unmodified would
return False there unconditionally). `build._head_is_current` then ANDs
whichever of the two trees this deployment actually keeps - skipping a head's
entire read only when EVERY live tree already reflects it - computed from
catalog columns `_heads()` already selected (`_Head.hash`, `label`,
`first_ts`, `session_uuid`), no SQL widening needed, same "safe by
construction" argument ticket 30 already relies on for `_migrate_locked`: a
wrong computed path just fails to find a manifest and falls through to a
full rebuild, never a wrongful skip.

Two things this review surfaced that ticket 30 itself did not need:

- `folder_is_current` checks the five `GENERATED_NAMES` files but never the
  JSONL beside them; `ccw build` had always happened to restore a deleted
  archive JSONL as a side effect of unconditionally reading from the store.
  Operator decision (2026-08-20): keep that repair rather than lose it
  silently - `_head_is_current` also checks `archive.sole_jsonl(folder) is
  not None`, one `glob()` per archived head.
- `build._mirror()` never forwarded `rebuild` to `write_session_folder`, so
  `ccw build --rebuild` had always silently done nothing to an
  already-current archive folder (masked because real drift always trips
  `folder_is_current` anyway - only a forced rebuild of a genuinely current
  folder exposed it). Fixed alongside, since the skip depending on `rebuild`
  meaning something in both trees is what made the gap matter.

**2026-08-20, ticket 31.3: THE TICKET'S OWN PREMISE WAS MEASURED AND FOUND
FALSE, BEFORE THE FIX WAS DESIGNED.** `harness/tickets/31-sweep-full-corpus-
cost.md` section 31.3 asked what cheap-but-honest signal could replace the
read+hash `sweep.py` pays for every one of the ~16,400 daily
`skipped_unchanged` items, on the premise that the read+hash IS the expensive
part. Timed directly (a 150-file sample over the real corpus): read+hash costs
~0.4 ms/file, ~7 s total for the day's skips - not the driver of a 34.5-minute
daily window. The real per-item cost is the machinery WRAPPED AROUND the hash:
`_is_subagent_file`'s full JSON parse (~44 s/day), and - hidden because
`capture.py`'s own `elapsed_ms` timer stops one line before it -
`record_event`'s per-item O_EXCL lock file, fresh `sqlite3.connect` +
`executescript`, and `BEGIN IMMEDIATE`/INSERT/COMMIT (~19 s/day, timed in
isolation against a throwaway copy of the real catalog).

Fixed by reusing `sweep.plan()`'s own shipped, tested skip decision
(`sweep.py` ~line 292: read, hash, compare against a `cataloged_hashes_
readonly` snapshot) on `sweep()`'s hot path instead of inventing a new
signal. The snapshot is taken ONCE, before the per-item loop, and never
updated mid-run: a session captured elsewhere during the sweep is simply
absent from it and takes the full path (fails toward more work), and two
files with identical content both new to one run still go stored +
duplicate-invocation exactly as before, because neither is in the snapshot
yet either (`test_two_identical_new_files_in_one_sweep_still_get_stored_
then_duplicate`, `tests/test_sweep_incremental.py`). R1 holds without an
exception - the skip is decided on the same sha256 `capture._capture_locked`
decides on, never mtime or size - and R9 holds - `capture_transcript` remains
the only thing that stores or catalogs; a wrong pre-filter answer only ever
costs a redundant full pass, never a wrongful skip.

**Operator decision, 2026-08-20: the ~16,400/day per-item `skipped_unchanged`
`capture_event` rows are replaced by ONE aggregate row per run**, action
`sweep-unchanged` (a name deliberately distinct from `skipped_unchanged` so
it can never be miscounted as one session's own event, R10/F6),
`session_hash = NULL` (the column was already nullable; `catalog.
record_event`'s signature had just never needed to say so), `detail = "<N>
unchanged"`. This keeps `ccw doctor`'s `fired` check (`MAX(at) FROM
capture_event`) moving on a day nothing new is stored, at the cost of one
transaction instead of thousands.

**THE HEADLINE NUMBER THIS ENTRY DOES NOT CLAIM.** Every per-item mechanism
named above sums to roughly 72 s across a corpus this size - nowhere near the
2,072.5 s (34.5 min) the daily job actually took on 2026-08-20. That gap
(~91%) was not explained by anything in this codebase and is not claimed to
be closed by this fix; the leading unproven candidate is the machine's own
independently-confirmed resource contention under 4+ concurrent sessions
(`python-process-resource-limits.md`, operator memory), which an isolated
timing measurement cannot reproduce. **What WAS measured, on this machine,
against the real 21,734-session corpus, immediately after this fix shipped:
a real (non-dry-run) `ccw sweep` completed in 81.9 s wall-clock** (18,976
items, 200 stored, 1 aggregate `sweep-unchanged` row of 17,080 - `at`
`2026-08-20T08:07:37Z`, `elapsed_ms` 386 for the pre-filter pass itself).
Whether the daily launchd run reaches a similar number depends on whatever
was producing the other ~91%, which this ticket did not identify and 31.4/
31.5 should treat as the standing open question rather than assume closed.

**Cheap check, done first as the next session's handoff asked: no genuine
post-31.3 launchd run exists yet.** 31.3 was committed and tagged 08:10-08:11
UTC on 2026-08-20. That day's 12:30-local (02:30 UTC) `com.captaincodeau.
ccw-sweep` run started and finished (02:30:02-02:38:17 UTC per its 16,382
individual `skipped_unchanged` rows) BEFORE the deploy - the pre-31.3 shape,
confirmed from `capture_event` directly rather than assumed. The only
post-31.3 data point remains the 81.9 s interactive run this same entry
already flagged as not representative of launchd's own environment. The
~91% gap stays open; tomorrow's 12:30 run is still the first real test.

**2026-08-20, ticket 31.4: DEBUG LOGGING SHIPPED, THE RETRY LOOP DID NOT -
AND READING THE CODE FOUND A BIGGER GAP THAN THE ONE THE TICKET NAMED.** The
ticket's own instruction was narrow: add logging around the post-`_archive_
source` steps in `capture._capture_locked`, confirm the actual exception on
the next real occurrence, and do not design a fix for an unconfirmed cause.
That shipped as written - `catalog.add_session` and `catalog.record_event`
(`capture.py`) are each wrapped in a narrow try/except that appends a
stage-labeled line to the existing O_APPEND audit log (`notify.append_log`,
`logs/capture.jsonl` - R2's sanctioned exception, no new write path) and then
unconditionally re-raises, so behavior is unchanged except for the added
line. Reading `_capture_locked` and its two callers before writing anything,
per the ticket's own discipline, surfaced a mechanism the ticket had not
named: the HOOK path (`_run_hook`, `cli.py`) already wraps every capture in a
never-raise boundary and reports any exception via `notify.report` (SPEC
2.6/F7); the SWEEP path (`sweep.sweep` -> `_capture_item`, `sweep.py`, called
by `_run_sweep` with nothing wrapping it, `cli.py` ~line 628) has **no
per-item exception handling at all**, so an uncaught exception from
`_capture_locked` during a sweep aborts the whole `ccw sweep` process before
its report is ever built - nothing printed, nothing logged, and every
still-queued item in that run silently deferred to the next sweep rather
than lost. This is a more complete account of "silently" than the ticket's
own framing (a caught-but-unreported failure); it is still analysis, not a
live occurrence, and the fix (sweep-side per-item exception handling) is
deliberately UNSHIPPED, matching the same "don't fix an unconfirmed cause"
instruction.

Also found by reading `catalog.py`'s `writing()` before writing the log
wrapper: `add_session` and `record_event` are two SEPARATE transactions on
one connection, so a session CAN end up cataloged (the `session` row
committed) with no corresponding `stored` `capture_event` row, if
`record_event` is specifically the one that fails - a real partial-state
case the new stage label distinguishes from "nothing cataloged at all"
(an `add_session`-stage failure) for the first time.

**Decision, recorded per the ticket's instruction: 31.3 does not make this
moot.** 31.3 removed the ~16,382/day `skipped_unchanged` catalog writes
entirely; the suspected contention population was always the FRESH-IDENTITY
`add_session`/`record_event` pair (`stored` rows, 753/day, measured today),
which 31.3 never touched - it only ever ran the skip path, which never wrote
`stored`. Lower overall daily DB traffic plausibly lowers contention
probability as a side effect; that is not the same claim as a fix, and it is
not measured. The retry loop stays where the ticket left it: blocked on a
confirmed exception, which has not recurred (0 `capture_event` rows with
`action='error'` in the live catalog, and neither new wrap has fired) as of
this session.

Oracle tests: `tests/test_capture_stage_logging.py` (new, 2), RED-confirmed
via `git stash` on `capture.py` alone. Gates: `uv run pytest` 1109 passed
(the sole remaining failure, `.envrc` untracked, predates this session and
is not a file either 31.4 or 31.5 touches), `uv run pyright` 0 errors,
`uv run ruff check` clean.

**2026-08-20, ticket 31.5: A SAMPLED `ccw doctor` CHECK, SCOPED TO RECENT
FOLDERS BY DESIGN.** `archive.verify_folder`'s "JSONL does not match manifest
source_hash" check is exactly the instrument that found the real broken
folder (1 of 21,669), but only when run by hand via `ccw archive --verify`.
`doctor.py` gained a new `desync` check (blocking, same as `overdue`):
`doctor._recent_archive_folders` collects every archive folder via the
existing `archive.walk_folders`, reads each folder-name-encoded start
timestamp (R12, never mtime - `doctor._folder_moment`, already used by
`overdue`), and re-sorts globally by that moment (walk_folders is only
chronological WITHIN one label). `doctor._desync` then runs `archive.
verify_folder` against just the `_DESYNC_SAMPLE = 25` most recent. Decision,
recorded rather than defaulted silently: a desync from an in-flight capture
failure shows up in sessions just captured, not one archived months ago, so
a small bounded recent sample catches the exact failure mode this ticket
exists for, without re-adding the O(everything) cost ticket 31 removes
elsewhere. An old, long-standing desync outside the sample is explicitly NOT
caught by this check - `ccw archive --verify` over the full tree (by hand,
or the weekly `com.captaincodeau.ccw-archive` job) stays the complete
answer. `ccw doctor`'s existing text-output compatibility surface (the
`hook` line and `Uncaptured: N session(s)` figure `ccw-watch` regexes) is
untouched: `desync` is a new, distinctly-named check appended after
`overdue`.

Oracle tests: `tests/test_doctor.py` (+2) - one CLI-level (tamper a real
archived JSONL, assert non-zero exit and the folder named in the report),
one in-process against `doctor._desync` directly (the sample size is a
module constant, not a subprocess-overridable flag) proving the scope
decision itself: an old tampered folder outside a sample of 1 is invisible,
the same folder back in-sample (25) is caught. RED-confirmed via `git stash`
on `doctor.py` alone. Gates: same pytest/ruff run as 31.4 above; `uv run
pyright` needed `# pyright: ignore[reportPrivateUsage]` on the two direct
`_desync` calls (no existing codebase precedent for a test calling another
module's private function, so this was the narrower fix over making
`_desync` public for a use it does not otherwise need). `tests/golden/
matrix-anchor` untouched (re-run directly, 61 passed) - doctor's output is
not part of the projected matrix.

Ticket 31 is CLOSED as of this entry: 31.1 (folded into 31.2), 31.2, 31.3,
31.4, and 31.5 all DONE.

**2026-08-20, ticket 27.3: `keep_objects = false` SHIPPED ON THE REAL
MACHINE, VERIFIED WITH A LIVE SESSION RATHER THAN A FIXTURE.** With the
operator's explicit go-ahead at the moment of the change (not a standing
authorization - this ticket's own banner requires it), `~/.config/
cc-warehouse/config.toml` gained the line, next to the existing
`keep_projections = false` it mirrors. `config.py`'s existing interlock
(refuses `keep_objects = false` without `archive_root` set) accepted it
without incident, confirmed via `ccw doctor`'s `config` line rather than
assumed from the file alone.

**Verification method, new to this project's practice: a real Claude Code
session driven through Herdr, not a test fixture.** Opened a session in a
Herdr-managed pane, got a real reply, exited it with `/exit` to fire a
genuine SessionEnd hook capture through the actually-installed, actually-
frozen `ccw` binary - the same one launchd runs, not the repo's `.venv`
copy. Confirmed on disk: `~/cc-warehouse-data/objects/` held exactly 22,030
files before and after (the vault stopped growing, not just stopped being
required to), the session's archive folder appeared under `~/cc-warehouse-
archive/`, its catalog row exists, and `logs/capture.jsonl` shows a clean
5 ms `"status": "ok"` line with no `post-archive-write failure` diagnostic
(31.4's new stage logging, itself only reachable by installing this
session's own commits first via `uv_tool_reinstall_current_project
--no-extras` and confirming the swap by reading the installed package's
source, not by trusting the frozen-mode banner). The same method also
re-verified 31.4 and 31.5 live before this change: a real hook capture, a
real non-dry-run `ccw sweep --quiet` against the actual 86-session backlog
(82.22 s wall-clock, 0 errors, matching 31.3's own 81.9 s figure), and `ccw
doctor`'s new `desync` check reporting 0 problems against real archive
folders throughout. Worth reusing for future capture-path changes: the unit
suite proves the logic; this proves the actually-deployed binary behaves the
same way against this machine's real hook, real config, and real backlog.

**2026-08-20, ticket 27.4: THE EXERCISE STEP CAUGHT A REAL GAP - `objects/`
IS NOT YET SAFE TO RETIRE - AND THE FIRST DIAGNOSIS OF IT, WRITTEN THE SAME
SESSION, WAS WRONG.** With the operator's go-ahead for the non-destructive
half only, `objects/` (2.6 GB, 22,030 files) was renamed aside on the real
machine and `ccw status`, `ccw verify`, `ccw build` run against what
remained. `status` and `verify` passed clean - `verify` already becomes
archive integrity under `keep_objects = false` (ruling (b), 2026-08-02) and
never touches `objects/` at all. **`ccw build` failed 4 of 21,460 sessions
with `FileNotFoundError` reading `objects/<hash>.jsonl`**, despite each of
those 4 already having a complete archive folder sitting right there.

**FIRST DIAGNOSIS, ENTERED HERE AND THEN CORRECTED THE SAME SESSION:** the
original entry claimed `build._read` reads `objects/` unconditionally with
no archive fallback. Rereading `archive.read_payload` (`archive.py:329-374`)
shows that is false - it already prefers the archive folder, VERIFIED by
re-hashing the folder's JSONL against the catalog's recorded hash before
trusting it, and only falls through to `objects/` on a MISMATCH. Confirmed
by computing `shasum -a 256` on all 4 archive JSONLs directly: all 4
mismatch their catalog row's hash. **The real mechanism is ticket 29's
already-open "Mechanism 1"** (`harness/tickets/29-which-copy-is-the-current-
one.md`, documented 2026-08-04/05): `build._heads` picks a session's head as
"the row no other row supersedes" (the newest INSERT), regardless of
whether that row's payload is the one that actually survived in the shared
archive folder - `write_source`'s deliberate "larger payload wins" rule can
leave an older, larger capture's bytes on disk when a newer-but-smaller
recapture arrives. **3 of the 4 failing sessions are the EXACT three uuids
ticket 29's own "blast radius" section already named** on 2026-08-04/05
(`80721130-...`, `17e372b3-...`, `c85f1e1b-...`) - not a new discovery,
re-found through a harder failure mode (`FileNotFoundError` instead of a
silently-correct fallback) because `objects/` was briefly gone. **The 4th
(`b087d6a2-...`) is NEW**: a fresh, same-day three-version supersedes chain
hitting the identical class, proving Mechanism 1 is still live, not a closed
historical case. Ticket 29 already scopes Mechanism 1's fix and names the
locked oracle test it must not break.

`objects/` was renamed back immediately; a second `ccw build` came back `4
built, 0 failed`, confirming both the symptom and the corrected diagnosis
without losing or risking anything. **27.4's delete step was blocked on
ticket 29 Mechanism 1 - RESOLVED the same session, see the next entry.**
Full account: `harness/tickets/27-collapse-to-one-folder.md`, 27.4.

**2026-08-20, ticket 29 mechanism 1: HEAD SELECTION NOW RANKS BY PAYLOAD
RECENCY, NOT INSERTION ORDER.** Scoped with the principal first, as both
this ticket's own text and `catalog._latest_version`'s docstring required
before touching `build._heads`/`head_for_short` ("the most load-bearing
pair of functions in the project"). The old predicate, "a row no other row
supersedes", picked the newest INSERT as head regardless of its own
payload's `last_ts` - `catalog.add_session` always points a new row's
`supersedes` at whatever was previously latest, so a late or out-of-order
capture could outrank a fuller, chronologically-later one whose bytes are
what actually survived in the shared archive folder (`write_source`'s
"larger payload wins" rule).

**The fix**: both functions now rank each session_uuid's rows via one
shared query fragment, `build._HEAD_RANK_CTE` - a `ROW_NUMBER() OVER
(PARTITION BY COALESCE(session_uuid, 'row-' || rowid) ORDER BY COALESCE(
last_ts, captured_at) DESC, captured_at DESC, rowid DESC)` - the SAME
ordering `catalog._latest_version` already used to pick a supersedes
target, so the two functions now agree (R9: one definition of "latest",
not two). The `COALESCE(session_uuid, 'row-' || rowid)` partition key keeps
a NULL-session_uuid row in a singleton partition of its own, preserving the
old predicate's existing behaviour there (a row with no uuid never
supersedes anything, so it was always its own head) - checked by reading,
not assumed, since a naive `PARTITION BY session_uuid` would have grouped
every uuid-less row into ONE partition and silently dropped all but the
newest from head status. `catalog.add_session`'s supersedes-chain-building
is UNCHANGED; only which row counts as head moved.

**Verified two ways.** (1) `tests/test_head_selection.py` (new, 2 tests):
the exact measured real-world shape (a fuller, chronologically-later
payload already stored; a shorter, earlier-last_ts capture of the same
uuid arrives AFTER it) proven to keep the fuller one as head, RED before
the fix via `git stash` on `build.py` alone, GREEN after; plus a regression
guard that ordinary in-place growth (the common case, where insertion
order and payload recency always agree) still promotes the newer, larger
version. (2) On the real machine, before AND after: the 4 sessions ticket
27.4's exercise found broken were checked directly against the real
catalog with the new ranking query - all 4 now resolve to the exact hash
already sitting in their archive folder (confirmed via `shasum -a 256`
against those same folders). The full 27.4 exercise (`objects/` renamed
aside, `status`/`verify`/`build`/`sweep --quiet`/a real live session end
via Herdr) was then re-run end to end: `ccw build` went from `4 failed` to
`0 failed` against the same unchanged 21,460-session corpus. `objects/` was
restored afterward; the delete itself was NOT run and still needs the
principal's explicit word separately, at the moment of running.

Gates: `uv run pytest` (1111 passed; the sole remaining failure is the
pre-existing `.envrc` packaging gap, unrelated), `uv run pyright` (0
errors), `uv run ruff check` (clean), `tests/golden/matrix-anchor`
untouched (61 passed, re-run directly - head selection is not part of the
projected matrix).

**What this does NOT prove**: a clean re-run over today's corpus does not
guarantee no other session hits this same class tomorrow through a chain
shape neither test constructs (three-plus versions with a more complex tie
pattern, for instance). The oracle tests pin the measured shape and the
ordinary case; they are not an exhaustive enumeration.

**2026-08-22, ticket 27.5/27.6: `root` STAYS SEPARATE FROM THE ARCHIVE -
DECIDED, NOT DEFAULTED.** Put to the principal as a real fork (the ticket's
own text: "decided rather than defaulted"), with 27.6's guard read done
first as the ticket ordered. The principal chose to keep them separate.

The guard read (27.6) surfaced a concrete cost for the alternative:
`cli.py:_run_archive`'s existing refusal (`if target.resolve() ==
config.root.resolve(): ... "must not be the warehouse itself"`) exists to
stop `ccw archive --to` from writing on top of the tree it reads from. If
`root == archive_root`, every ordinary `ccw archive --to <archive_root>`
call would resolve `target == config.root` and hit that exact refusal - the
guard would need its own rework before a merge could even run, not just the
new oracle test the ticket's own list already flagged.

That, plus the ticket's own recorded ARGUMENT AGAINST (an archive is
valuable because it does not change; `catalog.sqlite` and `locks/` are
churn inside the thing being backed up), settled it. No code changed: this
was already today's behaviour, so the decision is a recorded non-default
rather than a diff. The oracle test the ticket's own list named ("root ==
archive_root: a capture writes exactly one copy...") is now moot and not
written, since that shape was rejected rather than shipped.

**2026-08-22, ticket 27.7: RULING (b) WAS ALREADY IMPLEMENTED - closing the
ticket's paperwork, not new code.** Measured before assuming: `cli.py:
_run_verify` already redirects `ccw verify` to `_archive_verify` exactly
when `not config.keep_objects and config.archive_root is not None`, which
is the live config on this machine. `tests/test_retire_objects.py::
test_verify_checks_the_archive_once_the_store_is_retired` (and its
damage-detecting twin) already lock this in and were green before this
session touched anything. This landed earlier without a matching close-out
note on ticket 27 itself. No code or test change; the ticket's own status
is updated to reflect it.

**2026-08-22, ticket 27.8: FLIPPING `keep_objects`'S DEFAULT WAS ATTEMPTED,
MEASURED, AND REVERTED - `store.py` STAYS AS IS.** The ticket's premise
("dead once the vault goes") does not hold project-wide: `keep_objects:
bool = True` (`config.py:162`) remains the tool's shipped default, exercised
whenever `archive_root` is unset and whenever a config never sets the key
explicitly, so `store.put`/`get`/`has`/`verify_walk` are not dead code, only
unused on this one machine's explicit override.

Put to the principal with that framing; the principal chose to go further
and flip the CODE default too (`keep_objects` OFF by default once
`archive_root` is set, ON otherwise), which would have made the vault
genuinely unused in the common case and unblocked deleting it.

Implemented oracle-tests-first (`tests/test_retire_objects.py`, RED
confirmed before the `config.py` change), then the flip itself:
`_keep_objects` computing its `_bool` default as `not has_archive` instead
of a flat `True`. The changed slice's own tests, and the whole-repo `ruff`/
`pyright` gates, passed - but the FULL suite did not: **7 pre-existing
tests failed**, none of them incidental -
`test_an_unwritable_archive_still_stores_the_session` /
`test_the_store_still_holds_the_payload_too` (archive_durable),
`test_an_unwritable_archive_root_does_not_lose_the_capture` /
`test_the_ordinary_projection_survives_an_archive_failure` (archive_live),
`test_render_and_build_work_with_the_store_objects_removed`
(archive_reads), `test_a_plain_build_restores_a_deleted_archive_jsonl_
without_rebuild` (keep_projections),
`test_a_new_session_is_fully_rendered_even_when_the_rest_of_the_corpus_is_
current` (sweep_projects). Every one is a resilience test: the vault, ON BY
DEFAULT today, is what lets a capture survive an unwritable archive and
lets `ccw build` recover a deleted archive JSONL. Flipping the default
removes that safety net from every install that has set `archive_root` but
never touched `keep_objects` - which, per the field's own comment ("True by
default. Set false once the archive is proven"), was always meant to be an
explicit, per-operator, informed opt-in (exactly how ticket 27.3 did it on
this machine), not a silent global default change.

This directly contradicts R5 ("the conservative branch is the default"):
today's default (dual-write) IS the conservative branch, and flipping it
makes the LOWER-redundancy state the default without the operator ever
choosing it. `config.py` and `tests/test_retire_objects.py` were reverted
(`git checkout --`) back to the committed baseline; the full suite was
re-confirmed green afterward (1112 passed, ruff clean, pyright 0 errors),
with nothing left uncommitted.

**Verdict: `store.py` is not retirable today, by design, not by oversight.**
The vault stays the shipped default until a future session decides to
remove `keep_objects` as a feature entirely (making `archive_root`
mandatory and every install single-copy) - a materially bigger, still
undecided change with its own blast radius, not attempted here.

**2026-08-23, ticket 27.8: THE STILL-UNDECIDED CALL ABOVE WAS PUT TO THE
PRINCIPAL DIRECTLY AND DECIDED - KEEP BOTH, `store.py` STAYS.** Explained
in plain language, from source (`config.py:162`, `capture.py:189-261`, and
the 7 tests named above), as a straight choice: drop `keep_objects` and make
`archive_root` mandatory for every install (bigger change, a broken archive
then always fails loud), or keep the vault as an optional per-install safety
net (status quo, what today's shipped default already is). The principal
chose to keep both. This is the decision the paragraph above was waiting on,
not a deferral of it: **27.8 stays NOT DONE and `store.py` is not to be
retired without a new, explicit reason to reopen this**, same standing as
27.9. No code changed; this is a decision record only.

**2026-08-23: THE `ccw-watch` RED FLAG FROM 2026-08-22 ("desync: 5
problem(s)... missing transcript.md") INVESTIGATED - NOT A LIVE CAPTURE
BUG.** `ccw-watch`'s check is `ccw doctor`'s `_desync` (ticket 31.5), which
re-verifies only the 25 most recently captured archive folders each
SessionStart - a deliberately bounded sample, by its own docstring, not a
full-corpus check. Re-run cold this session: 0 problems, "capture is
working". That alone does not prove the earlier RED was noise, since the
sample window moves forward every session - an old, still-broken folder can
simply age out of the 25 without ever being fixed. So the claim was checked
the hard way instead of taken on the green re-run.

**The one named example (`...a89234dc-...`, project `CaptainCodeAU-
Tax_Bhencho`) was checked directly.** Its folder now holds a complete file
set (`transcript.md` included, `ls -la` confirmed), dated 22 Aug 12:37 local
- fixed, not still broken. Its catalog row explains the mechanism: the
session ended at `last_ts` 2026-08-21T10:23:28Z (matching the archive
JSONL's own mtime almost to the second, so the hook DID fire promptly and
land the raw payload), but `captured_at` reads 2026-08-22T02:30:43Z - the
catalog row and the rendered files (transcript.md etc.) did not land until
~16 hours later, matching the daily `com.captaincodeau.ccw-sweep` job's
schedule, not the hook's. No log line for either moment exists in
`logs/capture.jsonl` for this session's hash, at the hook's real time or the
sweep's - a genuine unexplained gap, but not one that changes the
conclusion: the safety net (daily sweep re-adopting anything the hook missed
or left incomplete) did its job, a day later than the hook would have. The
mechanism is not conclusively proven (no log survives to say whether the
hook attempted and failed, or never ran at all - a sleeping machine at
session-end time is consistent with everything observed and was not
disprovable either way), and is recorded as the LIKELY explanation, not a
certainty.

**Then the full archive was walked, not sampled - 22,580 session folders,
every one with a JSONL checked for `transcript.md`.** 506 were missing it.
Cross-referencing each against `catalog.session.hidden` (the same flag
`archive.verify_folder` already checks at `archive.py:982-984`, "Archived
without projections by design; only the name is checkable") found: 505 are
hidden sessions (warmup/no-summary; today's example was a `ClaudeProbe`
health-check session, 12 lines, <1s duration) - JSONL-only IS their correct,
by-design shape, not a defect. The 1 remaining has no catalog row at all,
but is not a session either: `wf_d5953815-844/undated_session/session.jsonl`
is a workflow journal (no `sessionId`, ruling (a)), sitting directly at the
archive root rather than under the `_not-sessions/journals/` home ticket
25/27 gave the other 7 - an inconsistency worth a future session's look, but
out of scope for "is capture broken" since a journal was never a session to
begin with. **Real bugs found across the full corpus: 0.**

**Verdict: capture is not broken.** The RED banner reflected a real,
already-self-healed transient (one session rendered ~16h late by the sweep
backstop instead of the hook), not an ongoing failure, and the full-corpus
audit found nothing else wrong. No code changed; this was an investigation
only. Worth carrying forward: `ccw-watch`'s RED state is described as
"clears when fixed, not when seen" - which is true of the underlying
`ccw doctor` output, but the check itself is a 25-folder rolling sample, so
a clean re-run is not by itself proof an issue is fixed; this session
confirmed it the slow way (naming the folder, walking the full archive)
rather than trusting the green sample alone.

**2026-08-23, ticket 32: the detached render child can fail with zero trace,
and nothing repaired it.** A real live incident: a captured session (JSONL +
catalog row both written, hook reported "ok") whose render child produced
none of its five generated files, with no crash report, no OOM/jetsam event,
no sleep/wake interruption, and no "error" line anywhere - the exception fired
somewhere before `_render_session`'s own try/except (cli.py), in a stretch
whose stdio is DEVNULL by SPEC section 5's locked "all stdio to DEVNULL, KEEP
verbatim" decision. The first instinct (redirect the child's stdio to a log
file) would have meant editing a LOCKED oracle test
(`test_hook_spawns_detached_render_child`, SPEC 2.5/5 KEEP) to make new code
pass - the "contract fences: narrow, never dodge" trap. Read SPEC.md section 5
instead: DEVNULL is the actual locked decision, not incidental. Shipped two
things that don't touch it: (1) `__main__.py` - used ONLY by the two detached
children (render, notify), never by the `ccw` console script, which maps
straight to `cli.main` - gained a catch-all that logs any otherwise-uncaught
exception to the existing `logs/capture.jsonl` before re-raising unchanged;
(2) `ccw repair`, a new verb, NOT a flag on `ccw doctor` - doctor's own module
docstring says "READ-ONLY BY CONSTRUCTION... not a nicety" and its text output
is `ccw-watch`'s external compatibility surface (ticket 28.22), so a write
side effect there was ruled out even behind an opt-in flag. `repair` shares
doctor's own bounded recency scan (`doctor.desync_detail`, promoted from
private so both call one instrument, R9) and re-renders whatever it flags via
the same `ccw render --session s:<key>` path a human would run by hand.
Verified on real data: `ccw repair` against the live 22,000+ folder archive
correctly reported "0 problems" and wrote nothing. Deliberately not done:
wiring `repair` into any scheduled job (a system-level change outside this
repo, left for the principal), and the original crash's exact trigger (kept
unconfirmed, matching ticket 31.4's own "don't design a fix for an unproven
cause" precedent - only the NEXT occurrence, if any, is now diagnosable).
Full account: `harness/tickets/32-detached-render-child-visibility.md`.

**2026-09-01: SPEC 8's "no summary -> hidden" rule amended (principal ruling).**
A red-team audit (launched to investigate a same-day capture-health false alarm)
independently re-checked an earlier session's own claim that folders missing
their five render files were harmless - found instead that the underlying
`hidden` flag was wrongly catching real work. `_summary_candidate` (parser.py)
answers "does this session have a good display title": no `type:summary` entry
and no non-meta user message with non-`<`-prefixed text. SPEC 8's KEEP verdict
reused that exact same signal to also answer a different question, "is this
session worth rendering" - and a session started by a slash command (command
text is `<`-prefixed, excluded from the title candidate on purpose) that then
runs autonomously with no further typed user text has NO summary candidate
even when the assistant did substantial real work afterward. Measured on the
live archive: 597 sessions carried `hidden=1`; sampling by size found the
smallest genuinely trivial (a bare `/exit`) but the largest real, substantial
work permanently unrendered with zero warning - one example 1,010 lines /
1.57MB / 216 assistant turns / 126 tool calls. ~101 of the 597 exceed 20KB, a
rough lower bound on how many are real sessions rather than noise.

RULED: decouple the two questions. The summary/title rule is UNCHANGED (still
"(no summary)" display text when there's no candidate, per SPEC 8's extraction
priority, which stays KEEP as written). Only the HIDDEN decision, for the
no-candidate branch specifically, now asks a second, independent question:
did the assistant produce real content (non-blank text or a tool call) in at
least two separate turns. Two, not one, so a single canned reply still reads
as a stub (matches the pre-existing `(no summary)` oracle fixture, which
needed no change). The "warmup" branch (a candidate exists but reads as
`warmup`) is untouched - this amendment narrows the no-candidate branch only.
Implemented as `parser._has_substantial_engagement`, consulted only when
`_summary_candidate` returns `None`. Oracle tests added: a slash-command-only
session with no follow-up stays hidden, a slash-command session with 2+ real
assistant/tool turns is not hidden, and a single bare assistant reply (the
old fixture's shape) still is - all three pass, and the full existing suite
(1,201 tests) passed unchanged, meaning this is a strict narrowing, not a
behavior change for anything the old suite already pinned. Full account and
the recovery run against real data: `harness/tickets/33-hidden-flag-recovers-
real-sessions.md`.

**2026-09-01, ticket 34: two swallow-and-cry-wolf defects, both from the same
red-team audit, both fixed.** 34.1: `build.py` `_mirror` and `cli.py`
`_mirror_to_archive` each swallowed the exception from
`archive.write_session_folder` on the theory that DESIGN 12 forbids a
detached child from turning a stored capture into a lost one. That
over-reached - each function's ONE caller already has its own correctly-
designed outer handler for exactly this failure (`_render_session`'s
best-effort-notify-and-exit-1 contract, `build()`'s per-head R10 "name it
and carry on"), and the inner swallow only hid the failure from it. FINDINGS
F7 names this shape directly and DESIGN section 13 forbids it ("item-level
errors: report + skip item, never reclassify"); no contract amendment was
needed, only removing code that already contradicted the locked rules. Real
consequence, 2026-08-04 (`cli.py`'s own `_run_sweep` comment): a sweep stored
642 sessions with zero rendered pages, invisible until a manual `ccw archive
--verify`. Fixed by deleting both inner `except Exception: return` blocks.
34.2: `ccw doctor`'s desync check (`_DESYNC_SAMPLE`, ticket 31.5) cannot tell
"still queued behind a sweep-triggered `build()` batch" from "genuinely
broken", and sampled mid-batch on 2026-09-01 (measured: one session took
7m14s from capture to rendered inside a 446-session batch; doctor sampled 24
seconds after that session was captured) - the real mechanism behind a live
`ccw-watch` RED "capture is NOT working" false alarm the same day. Fixed with
two carve-outs, narrowed to missing-generated-file problems ONLY (a hash
mismatch, bad manifest, altered sub-agent, or bad folder name is never
excused, regardless of timing): a new `store.lock_is_held` (pure read) lets
`_desync` treat a folder as pending while the sweep or build lock is held by
a live process, covering the bulk-batch case for as long as it actually
takes rather than a guessed duration; a 120-second grace window covers the
live hook's own single-session detached render child, which holds no lock at
all. Pending folders are still counted and shown in the detail text, just
excluded from the blocking exit code. `desync_detail` (shared with `ccw
repair`) is unchanged. Full account: `harness/tickets/34-swallowed-render-
errors-and-batch-false-alarms.md`.

**2026-09-01, ticket 35: durable logging extended to `ccw build` and `ccw
repair`.** Operator request, following the ticket 34 fixes: "if these
different types of situations or edge cases emerge, then everything gets
logged in some file". `notify.append_log`/`logs/capture.jsonl` already
covered hook captures, sweep's per-item capture failures, and (since ticket
34) render-child failures - but `ccw build`'s per-item failures (whether run
directly or via `ccw sweep`'s own post-capture call), and BOTH of `ccw
repair`'s outcomes, only ever reached stdout/stderr, durable exactly when the
caller happened to be redirected to a file. Worse for `ccw repair`
specifically: `--quiet` (the scheduled job's own flag) suppresses the stdout
summary entirely, so a run that silently FIXED a real problem left no trace
anywhere that it had ever run - "it worked" was strictly less recoverable
than "it failed" (which at least reached stderr). Two new helpers in
`cli.py`, `_log_build_failure` and `_log_repair_outcome`, extend the SAME
audit log (R9) rather than inventing a parallel one - matching this
project's established convention (capture.py's `_log_stage_failure`,
`__main__.py`'s `_log_crash`): the identical six-field schema, the extra
context (which entry point, which outcome) folded into `message` rather than
a new JSON key, so nothing that already reads `capture.jsonl` needs to
change. `ccw repair`'s log calls fire regardless of `--quiet`, by design -
quiet only ever controlled the human-readable summary. Full account:
`harness/tickets/35-durable-logging-for-build-and-repair.md`.

**2026-09-07: a hook command that NAMES a script must have that script present
(`ccw doctor`'s `hook` check).** `_mentions_ccw` had two paths and only the second
touched the filesystem: the first returned True as soon as the command STRING
contained `ccw` or `cc-warehouse`. Our own registration is
`python3 ${CLAUDE_PLUGIN_ROOT}/hooks/ccw-hook.py`, and `ccw` is a substring of the
FILENAME, so the string path fired and returned before the `is_file()` check on the
second path was ever reached. Proved by execution before being fixed:
`_mentions_ccw(cmd, Path('/nonexistent/plugin/root'))` returned True. The plugin runs
from a CACHED clone that can simply be deleted, so doctor printed `ok hook` while
capture was dead - a false green in the tool whose whole job is to stop a broken thing
looking healthy, and the same shape 0.1.2 fixed one instance of.

THE DECISION, and why it is narrow rather than absolute: requiring a file
unconditionally would BREAK a legitimate registration, because a bare `ccw hook` in
settings.json names no script path at all (the command resolves from PATH) and the
string-match branch exists precisely to accept that form. So the rule is: if a command
contains a token that LOOKS like a script path, that file must exist, whatever else the
string mentions. That case is pinned by its own control test rather than left to
reasoning, because requiring a file unconditionally was the first instinct.

CONSEQUENCE ACCEPTED DELIBERATELY: this converts a current false `ok` into a real FAIL,
which MOVES `ccw doctor`'s exit code on an affected machine. That exit code is the signal
`ccw-freshness-check.py` escalates on, and it is the intended behaviour - an unrunnable
hook should reach that escalation. `ccw-watch` no longer parses doctor at all (narrowed
by its own project the same day), so the text change reaches no other consumer;
`tests/test_doctor_external_contract.py` passes unchanged.

Found by the `fifty-shades-of-dotfiles` session red-teaming its OWN watcher and handing
the observation over as an observation about their side, then verified here rather than
accepted on report. The related requirement that doctor also check the hook can EXECUTE
(not merely that it is registered) stays FILED, not built:
`contract/PROPOSALS/doctor-checks-the-hook-can-execute.md`.

### 2026-09-08, ticket 38: the three sidecar rulings

**RULING (c), SIDECAR IDENTITY.** Ruling (a) (2026-08-02) decides identity from
CONTENT: a file is a session if any entry carries a `sessionId`. A sidecar file
cannot answer that question at all - a `hook-<uuid>-stdout.txt` under
`tool-results/` is captured stdout, carrying no identity of its own. So:

> A sidecar file belongs to the session whose transcript sits beside the sidecar
> dir. The transcript's identity is still decided from its content (ruling (a));
> the sidecar dir is located by that content uuid first (`<proj>/<session_uuid>/`)
> and by the file stem second. The dir name is a source-layout FILTER, the same
> exemption `sweep.py` already has for the `agent-` prefix under the F4 fence. It
> is never used to file a sidecar whose transcript is absent as if it were a
> session.

THE ORDER IS NOT COSMETIC and one real file shape proves it:
`<uuid>.orphaned-<n>-<hash>.jsonl`, whose stem is not the bare uuid. Exactly one
exists in the live source tree, and a stem-keyed lookup misses its `<uuid>/` dir
entirely - the gap `capture.py` has carried since ticket 21. The stem fallback
still exists for a payload whose content carries no uuid.

R1 IS UNAFFECTED. A sidecar file is still identified by its own sha256 like every
other file the archive holds; what ruling (c) decides is only WHICH SESSION FOLDER
it lands in, which R1 never spoke to.

**RULING (d), STRANDED SIDECARS.** 91 `<uuid>/` dirs in the live source tree have
no `<uuid>.jsonl` beside them; 39 hold `tool-results/`, 0.9 MB in total. They are
copied to `<archive>/_not-sessions/stranded-sidecars/<dir_name>/` with a
`stranded.json` note recording the dir name as a LABEL, never claimed as identity.
Why copy rather than merely count them: `_not-sessions/` already exists for
payloads with no session identity (ticket 25.6), the archive is the deliverable,
and 0.9 MB is the entire cost. The alternative - leave them where they are and
report the number - loses nothing TODAY only because `~/.claude` is never deleted,
and leaves the archive knowingly incomplete against the day that changes.

REFINED DURING EXECUTION, 2026-09-08, and the refinement is load-bearing. "No
transcript BESIDE this dir" is not the same question as "no transcript ANYWHERE":
of the 39, four have a session folder in the archive already (their transcript
moved, or was captured from another project dir). Filing those under
`_not-sessions/` would put a KNOWN session's data in the drawer reserved for
unknowns. The sweep therefore builds one `uuid -> archive folder` map from the
two-level listing it already pays for, files those into their real session folder,
and reserves `stranded-sidecars/` for the genuinely homeless.

**RULING (e), HOW AN UNKNOWN SIBLING GETS ATTENTION.** Taken 2026-09-06 by the
principal: an informational `ccw doctor` line PLUS an OS-level alert.

The `sidecars` doctor line is NEVER BLOCKING. It does not move doctor's exit code,
so `ccw-freshness-check.py`'s escalation and `ccw-watch`'s banner are untouched by
it. That is deliberate and it is the ticket 24.7 lesson applied: a chronic non-zero
figure that paints a red banner every session teaches the operator to stop reading
banners, and the `Uncaptured: N` figure on this machine (250-350, permanently, on a
healthy install) is the proof that this shape occurs in practice.

Attention comes instead from a new desktop-notification sink fired at the MOMENT a
new anomaly is recorded - the notice file changed to a non-empty set - once per
session per change. The dedup is the notice compare itself, so it cannot nag daily.
The same sentence goes to the existing voice sink.

THE GUARD THIS RULING DEPENDS ON: the release must ship `tool-results` and
`workflows` in the known-names set, or every install alerts on day one for two
things we already know about. That is why ticket 38 archives `workflows/` rather
than deferring it, despite it being 9 dirs and 1.1 MB.

### 2026-09-08, ticket 39: how a session-keyed store is discovered

**THE QUESTION THIS SETTLES.** Ticket 38's stores sit BESIDE a transcript, so the
transcript's own directory leads to them. Ticket 39's sit beside `projects/`:
`~/.claude/file-history/<uuid>/` is one store shared by every session on the
machine, 1,056 directories deep. Location cannot identify anything there, so the
join has to be on the SESSION ID, which comes from the payload's content (ruling
(a)) and never from a path.

**THE PLAN SAID CATALOG-DRIVEN. THE CODE SCANS AND JOINS, and the difference is
worth recording rather than leaving as a silent deviation.** The plan required
walking the catalog's session list and stat-ing each uuid, on the stated ground
that a directory NAME must not become an identity (F4). Scanning the store once and
joining second reaches the same join from the other end and keeps exactly that
guarantee: the name is still only a filter deciding which directory is worth
reading, and what decides where the bytes land is the archive folder that uuid
resolves to.

What scanning ADDS is the reason it was chosen, and both halves are rows in the
plan's own risk table. Iterating the catalog can only ever find directories it
already knows about, so two cases are invisible to it by construction: a directory
whose name is not a session id at all, and a session's snapshots whose session
left `~/.claude/projects` before the archive saw it. **42 of the live 1,056 are in
the second state.** A discovery method that cannot see the thing the risk table
requires reporting is the wrong method, however correct its motive.

It is also 30 times cheaper: two scandirs for the whole machine against two stats
per catalogued session, of which there are 29,567.

**TWO MEASUREMENTS CORRECTED THE PLAN, both taken on the live tree 2026-09-08.**
The plan expected roughly 5% of `file-history/` directories not to be bare session
uuids; today NONE are (1,056 of 1,056, same regex as the control), and they are
flat rather than nested. And `todos/` is 3 files of 2 bytes. It is archived anyway:
a store the code NAMES but nothing copies is the "parses, is tested, does nothing"
shape ticket 38's fence exists to forbid, and the mechanism is free once the
companion machinery is shared.

**`~/.claude/MEMORY/` IS EXCLUDED and stays excluded here.** It is not session
keyed, so it does not fit this mechanism at all, and its destination was being
moved by another session on the day this was planned. Ticket 40 owns it.

**ONE MAP, FOUR NAMES.** `archive.SIDECAR_MANIFEST_KEYS` became
`COMPANION_MANIFEST_KEYS` covering `tool-results`, `workflows`, `file-history` and
`todos`, so `_with_companions`, `_companion_problems`, `folder_is_current` and
`companion_records` cover the new stores with no new code. Where the bytes come
from differs; everything after they are found is identical, and a parallel set of
`*_external_*` twins would have drifted from the originals the first time either
was touched (the architecture board's C12, applied rather than cited).

### 2026-09-08, ticket 39 continued (39c-39g): three decisions worth keeping

**One sweep pass, not three, for everything `history.jsonl` touches.** 39c (the
whole-file snapshot) and 39d (the per-session split) started as separate
functions and were consolidated into one, `sweep._process_history`, that reads
`~/.claude/history.jsonl` exactly once and does both from that single read - 39e
(paste-cache) then hangs its own gather off the same per-session loop. The
alternative (three independent passes, each re-reading and re-parsing the file)
would have tripled a cost measured at 0.11s for the whole file - cheap enough
that the consolidation is about not reopening an 18k-line JSON parse three times
a day forever, not about correctness.

**Paste-hash extraction got its OWN parse pass rather than widening
`split_history_by_session`'s return shape.** The literal plan text said 39e
should reuse "39d's in-memory sessionId index rather than re-parsing." Read
strictly, that would mean widening `split_history_by_session` (39d, already
shipped and independently red-teamed by two reviewers) to also emit
paste-content-hash groupings from the same loop. Decided against: the function's
existing shape had just been verified line-by-line against real data, and the
saving from merging the two loops is a second 0.11s parse - the exact same
"already cheap at real scale" observation to the letter above, so there was no
correctness or cost reason to reopen already-verified code. `paste_hashes_by_session`
is a second, independent pass over the same bytes `_process_history` already
read once from disk; only the JSON-parse loop repeats, not the disk read.

**A refusal-visibility gap was fixed as a class, across two tickets at once,
because two independent red-team reviews converged on it.** A refused
same-name-different-bytes write (R5) inside both `_gather_external` (file-history/
todos, 39b) and the new `_gather_pastes` (pastes, 39e) reached
`logs/capture.jsonl` and nowhere else - not an `ItemOutcome`, and for
`_gather_external` specifically, never the persistent `sidecars.json` notice a
`copy_companion_dir` refusal already reaches. Two reviewers, attacking from
different angles (test-coverage gap; behavior-visibility gap), landed on the
same root cause independently - the RedTeam skill's own convergence rule
("weaknesses that many agents independently land on are your critical
findings") is why this was fixed immediately rather than filed as a follow-up:
fixing only the new (39e) half while knowingly leaving the old (39b) half broken
would have been the instance fix this project's own standing lesson explicitly
warns against ("extract the class, not the patch").

**A full persistent-notice-plus-desktop-alert mechanism for paste-cache
anomalies was scoped OUT of 39f, deliberately, not overlooked.** Sidecars get
this treatment because `_archive_sidecars` already owns a per-transcript
`SidecarScan`/`write_sidecar_notice` call to hang it off. `_process_history` is a
structurally separate whole-file pass with no equivalent call to hang anything
off; giving pastes the same persistent-notice treatment would mean merging two
sweep passes that currently have no reason to know about each other - a bigger
architecture change than one config-key-and-doctor-line slice warrants. The
transient per-run sweep-report outcomes (`"pastes-refused"`/`"pastes-missing"`)
are real, non-nothing visibility in the meantime; a future ticket that wants
full parity with sidecars' persistent treatment would need to merge the passes
first.

### 2026-09-09, ticket 37 Part B: detach the hook's slow copying, report failures via a log a daily job reads

**The shape of the eventual fix was ruled on before the diff itself was scoped.**
Found the same day: `ccw-hook.py`'s SessionEnd process sometimes never reaches its
own `ok`/`error` line at all - `started` with nothing after it, no catalog row,
just the raw archive folder - and it correlates with payload size (the day's two
largest sessions were the two that failed, every smaller one was fine). The
mechanism candidate (from ticket 42's own unranked design list) is moving the
hook's synchronous sidecar/external-file copying (`capture.py:440-547`) off the
SessionEnd timing budget entirely, at the cost of losing that piece's ability to
report a failure back synchronously the way the rest of the hook does.

**Ruling: report failures from the detached work via a durable log a daily job
reads, not synchronously.** This is a straight reuse of a shape this project
already has three working instances of - `sidecars`/`history`/`prompts`, each a
non-blocking `ccw doctor` line reading a durable record rather than trying to
surface trouble the instant it happens (ticket 38 ruling (e)'s reasoning applies
unchanged: a detached child cannot report synchronously by construction, so the
question was never "sync vs async," it was "which of the patterns we already
have does this reuse"). Rejected implicitly: inventing a fourth, different
reporting shape for this one case, which would be a new thing to maintain for no
gain over the three that already exist and are already tested.

**Not built this session, and that gap is deliberate, not an oversight.**
Scoping the actual diff needs real decisions this ruling does not answer on its
own: where the detached child's log lives, which existing daily job (`ccw
repair`, most likely, since it already runs right after sweep) reads it versus
whether it needs its own, what the new `ccw doctor` line's wording and blocking-
ness should be (non-blocking, per every sibling case, but that still needs
saying explicitly), and how `ccw-freshness-check.py`'s own "must not import
`cc_warehouse`" constraint interacts with whatever `notify`-adjacent primitive
gets reused. That is a real design pass, not a mechanical follow-through of this
ruling, and was left for a dedicated session on purpose rather than rushed under
a session whose original scope was the freshness check's alerting, not this
mechanism's actual fix. Full incident evidence and the operator's own words:
`harness/tickets/37-*.md`'s 2026-09-09 dated section.

### 2026-09-09, ticket 37 Part B, same day: the deferred diff scoped and built

Two decisions taken measuring rather than guessing, both diverging from the
first pass at scoping this above.

**All four companion calls detach, not only the two the original ruling
named.** Measured before writing any code: sub-agents alone are 14-18 MB /
~90% of hook elapsed time on a big session, and the slowest real capture in
two days (4,331 ms) never came close to either timeout budget - independent
proof the hook is being killed by a signal, not a timeout, so shortening the
window (not merely trimming ~10% of it) is what actually moves the odds.
Confirmed with the operator before building past the original ruling.

**The stale-manifest render failure (this file's own 2026-09-09 addendum,
`abaece35`) is NOT a `build._heads` ranking bug.** The plan guessed it was;
reproducing it end to end (a scratch archive_root, a monkeypatched
`catalog.add_session` failing right after a real `_archive_source` write)
showed the real mechanism instead: the archive write succeeds and durable,
but that SAME capture's own catalog-row insert then fails (ticket 31.4's
already-documented sqlite-contention shape), leaving archive bytes at a hash
no catalog row names. `ccw repair` cannot fix this by construction - it only
ever re-renders from a catalog row, and none matches. Per this file's own
stated posture on a wrong guess, no fix was forced through for the render
path; `store.get`'s message (below) already turns the operator-facing symptom
from a contextless crash into one naming the hash and vault root, and the
already-working recovery is the next `ccw sweep` re-capturing the source once
it stabilizes.

`store.get()` also gained a clear message on any read failure (still an
`OSError`, same concrete subclass, so the one existing `except OSError`
caller in `archive.py` is unaffected): the bare form's `repr()` - what
`notify.report`'s error path actually formats with - drops the filename
entirely, confirmed live on the operator's `keep_objects=false` machine.

Full account, including the acceptance numbers and the one open question left
for the operator (whether `ccw repair` should also read `capture.jsonl`'s own
error line to enrich its report): `harness/tickets/37-*.md`'s "Part B DONE,
2026-09-09" section.

### 2026-09-09, ticket 42 #4: `ccw status`'s "Recent errors" repointed at the log, not the catalog

`catalog.record_event` is never called with `action="error"` anywhere in this
codebase (verified independently: `capture.py:225`, `capture.py:264`,
`sweep.py:162`, none of the three call sites pass it), so `status.status_text`'s
"Recent errors" query against `capture_event WHERE action = 'error'` was
permanently empty regardless of what was actually failing. The ticket offered
two fixes (wire errors into the catalog, or relabel/remove the section);
`status._recent_errors` now reads `logs/capture.jsonl` instead, a third option
found while scoping. Every real error source already writes there via
`notify.append_log`'s shared six-field schema, and the JSON-lines parsing
pattern is the same one `doctor._companions_stalled` already uses for a
different check. It also turned out to match section 7's own `ccw status`
contract ("reads catalog + log"), which this session was quoting from this very
file when it noticed the shipped code had drifted from it. Full account:
`harness/tickets/42-*.md`, `harness/HANDOFFS.md`'s fortieth handoff.

### 2026-09-09, ticket 42 #5: the reconciliation check, and why `ccw doctor`'s line reads a ledger instead of re-deriving the answer

Built the Finding-5 reconciliation check (`src/cc_warehouse/reconcile.py`):
`find_unrecoverable` cross-checks a capture error's session against the source
tree, the archive, and the catalog, all three, before calling it permanently
lost. Measured before building: the real figure was 21 unrecoverable sessions,
not the 3 ticket 41 named. A dedicated Plan agent (model tier `opus`, per this
session's own model-rung reminder) scoped the design; its plan had `ccw
doctor`'s new line run the SAME expensive cross-check as `ccw repair`, just
unbounded instead of windowed. This session judged that unsafe on its own
evidence and diverged from the agent's plan on this one point: `ccw doctor`
runs on every SessionStart via `ccw-freshness-check.py`, and ticket 41 Finding 1
already caused a real SessionStart timeout once, from an unrelated bug -
handing doctor's hot path a second way to reproduce that symptom was not worth
the doctor line's cost savings.

**Ruling: doctor's line reads only `known_unrecoverable_count`, a cheap parse
of the dedup ledger `ccw repair` already writes back into `capture.jsonl` -
zero directory walks. The expensive cross-check (`find_unrecoverable`) is
reserved for `ccw repair` (daily, off the interactive path) and the new
explicit, read-only `ccw reconcile` verb.** Proven, not just asserted: a test
monkeypatches `find_unrecoverable` to raise and confirms `doctor.diagnose`
never reaches for it.

Verified live, with the operator's go-ahead: `ccw repair` announced 15 newly-
confirmed unrecoverable sessions (14-day alert window; `ccw reconcile`'s
unbounded view shows all 21), wrote the dedup record for each, fired one real
desktop+voice alert for the batch, and a second run stayed silent. Full
account: `harness/tickets/42-*.md`, `harness/HANDOFFS.md`'s forty-first
handoff.

### 2026-09-09, ticket 42 #2/#3/#7: the logs stop lying, and `ccw archive` deliberately does not get a run summary

Three of ticket 42's ranked items closed in one session, one theme: the
durable logs did not report what actually happened. Confirmed on real
machine data before building: `~/.claude/logs/ccw-hook.log` held 1,238 rows
for `ccw-hook` and never once wrote `error`, because the wrapper decided
ok-vs-error purely on `ccw hook`'s exit code, and `capture_transcript`'s own
GRACEFUL `error` result (R5/R10) deliberately never sets that to non-zero.

**#3**: `sweep._log_item_failure` widened to take a `detail: str` instead of
an `Exception`, so `sweep._capture_item` can log the SAME writer for both a
raised exception and a graceful `CaptureResult(action="error")` return -
before this, only the raised-exception shape reached `capture.jsonl`, so the
identical failure via the live hook was recoverable and the sweep path's own
was not, and `reconcile.find_unrecoverable` (ticket 42 #5, shipped the same
day this gap was found) could never see it.

**#2**: a new `cli._log_run_summary` helper, one durable record per `ccw
sweep`/`ccw build` INVOCATION (not just per failed item), written REGARDLESS
of `--quiet`, mirroring `_log_repair_outcome`'s own contract exactly.
`reconcile._EXCLUDED_PREFIXES` gained `"sweep: "`/`"build: "` so a run summary
(names no session) is never misread as a lost session.

**Ruling, found by execution rather than planned: `ccw archive` does NOT get
a run summary, unlike sweep/build.** The first attempt wired one in and broke
a real, load-bearing contract pinned by an existing oracle test in
`test_archive_cli.py`: `ccw archive --to DIR` builds the tree BESIDE the
warehouse it reads, touching nothing under `config.root`, which is the whole
safety argument for running it against a live warehouse. A `capture.jsonl`
write IS a warehouse write. Ticket 41 Finding 2's actual incident was about
`ccw sweep`; extending "the same treatment" to archive "for consistency" (the
ticket's own phrasing) would trade a tested invariant for a log line the
verb's own scheduled job already gets from stdout (`ccw-archive.log`,
`docs/operations.md`). Reverted the archive call sites; kept a scope note in
`cli.py` and a positive oracle test
(`test_archive_writes_no_capture_jsonl_record_of_any_kind`) proving the
warehouse's log is untouched by a real archive run.

**#7**: `cli._run_hook` prints one outcome line to stdout before returning
(always 0, SPEC 2.6/F7 unchanged) - `"ok: captured"` / `"error: <detail>"` /
`"skipped_unchanged"` / `"skipped_disabled"` / `"duplicate-invocation"`, the
exact string `_report_capture` already computed internally, just never
surfaced. `plugins/cc-capture/hooks/ccw-hook.py`'s wrapper reads the child's
last stdout line: one starting with `"error"` logs as a NEW status,
`"capture-error"`, never plain `"error"` - `ccw hook` already speaks a
graceful failure itself (`notify.SPEAKING_STATUSES` includes `"error"`, and
the wrapper hands the child `CCW_VOICE_URL`), so the wrapper's own voice gate
(`if status in ("ok", "started", "capture-error"): return`) stays out of it
rather than doubling the alert. **Operator ruling recorded**: no second voice
alert for this case, confirmed via AskUserQuestion before building. Deploy-
order safety is structural, not incidental: an OLD `ccw` against the NEW
wrapper prints nothing (unchanged behaviour, logs `ok`); a NEW `ccw` against
the OLD wrapper still logs `ok`, with the truth folded into `detail` instead
of lost - pinned by
`tests/test_cc_capture_hook_started.py::test_old_ccw_with_no_outcome_line_still_logs_ok`.

**Deliberately NOT built this session (see the priority queue for why)**:
ticket 42 #6 (the hook-dispatch-gap detector) and the two unranked
design-tradeoff items - one of which, "move the hook's synchronous
sidecar/external copying off the SessionEnd budget," was ALREADY CLOSED by
ticket 37 Part B earlier the same day (`cd84020`), making the ticket file's
own text there stale; corrected in the same pass as this entry.

Full suite 1593 passed, ruff and pyright strict clean, project-wide, verified
twice after the archive-logging revert. Full account:
`harness/tickets/42-*.md`, `harness/HANDOFFS.md`'s next handoff.

### 2026-09-09: the test suite could pop REAL desktop notifications; new `CCW_DESKTOP_ALERTS` env override

The operator saw two real macOS notifications naming `d3111111`/`zzz-probe` -
both hardcoded test fixture constants, not real data. Root-caused by reading
`notify.alert` directly: it fires a real `osascript` call whenever
`config.desktop_alerts` is true (the default, ticket 38 ruling (e) - correct
for real users) and `sys.platform == "darwin"` (genuinely true on this
machine, untouched by any mock). Several test files exercise the exact
"unarchived sibling"/"refused sidecar" anomaly this alert exists for, and
their own `configure()` helpers write a complete `config.toml` that never
mentions `desktop_alerts`, so the true default applied for real.

**Two fix shapes were tried and rejected before landing on the right one.**
A per-file `monkeypatch.setattr(notify, "alert", ...)` fix (the pattern
`test_sidecar_signal.py` already uses correctly for its OWN dedup tests) only
protects `run_cli` (in-process) tests - `run_ccw` spawns a REAL subprocess,
and an in-process monkeypatch cannot reach across that boundary. Confirmed by
finding a THIRD, unmocked leak inside `test_sidecar_signal.py` ITSELF (a file
that already mocks `alert` carefully elsewhere): `test_the_notice_is_
rewritten_to_empty_lists_when_the_anomaly_goes` uses `run_ccw` and was never
protected. A per-fixture config.toml write (pre-seed `ccw_env`'s own file
with `desktop_alerts = false`) was rejected too: a test's own later,
complete `config.toml` write simply overwrites it.

**Shipped: `CCW_DESKTOP_ALERTS`, a new honored env var mirroring
`CCW_OPEN_FOLDER`'s exact pattern** (`config.py`'s `ENV_VARS` tuple and
`load_config()`'s override block). Env beats file per this module's own
documented precedence order, so it survives regardless of what any test's
own `config.toml` says - the property the other two shapes lacked.
`tests/conftest.py`'s `ccw_env` fixture now sets `CCW_DESKTOP_ALERTS=0` for
every test that uses it. Real users are unaffected: nothing sets this
variable on a real machine, so `config.toml`/the field default (`True`)
still governs exactly as ticket 38 ruling (e) intended. A test that wants
the REAL `alert()` behavior still can: `test_sidecar_signal.py`'s own unit
tests construct `Config(...)` directly, bypassing `load_config()` and this
env var entirely, and its dedup tests monkeypatch `notify.alert` itself,
which never reads this flag either way.

Proven, not just argued: `tests/test_config.py` gained three oracle tests
(env overrides a file that turns it on, env can also turn it on, no env
leaves the file value alone); `tests/test_sidecar_signal.py` gained
`test_a_real_anomaly_never_pops_a_real_notification_in_the_test_sandbox`,
which spies on the exact `subprocess.Popen` call `notify.alert` would make,
with `sys.platform` left as this machine's REAL value (not monkeypatched
away, so a false pass from mocking the wrong thing is not possible), and
confirms the anomaly is still correctly recorded in `sidecars.json` - only
the OS-level side effect is suppressed. Full suite 1597 passed (up from
1593), ruff and pyright strict clean.

### 2026-09-10, ticket 42's last unranked item: declined, not built

The remaining unranked item in ticket 42 was "register capture logic in
`settings.json` directly, alongside the plugin's `hooks.json`" - a proposed
hedge against Claude Code's still-open plugin-loading bug (#16288: plugin
hooks load fire-and-forget async at startup, and dispatch for non-startup
events doesn't wait for that load to finish, so a plugin-registered hook can
silently never fire). The ticket text itself never proposed a concrete
change, only flagged the trade-off against this repo's existing hard rule
that `cc-capture@cc-warehouse` is THE one live capture plugin, verified via
`enabledPlugins` (CLAUDE.md).

Presented to the operator as three options: (A) add a real second hook
registration in `settings.json` - safe to double-fire since capture is
content-addressed and idempotent, but creates two hook configs that must be
kept in sync forever, which is exactly the "which plugin is actually live"
confusion class CLAUDE.md's hard rule already exists to prevent; (B) rely on
the backstop that already exists - the daily `ccw sweep` plus ticket 42 #6's
`ccw doctor` dispatch-gap check, both already live, which catch a missed
hook on the next scheduled run rather than instantly; (C) drop the idea
outright.

**Operator chose (B).** No code was written. The item is closed as
considered-and-declined rather than left open indefinitely: the existing
sweep + doctor #6 combination is judged sufficient, and a second hook
registration was judged to trade an instant-detection gain for a permanent
two-configs-drift risk that was not worth it. If a future session finds the
sweep/doctor backstop is not catching a real miss in practice, re-open
option A with that evidence in hand rather than building it speculatively
now.

### 2026-11-02 - project memory is archived, and the archive never forgets it

`~/.claude/projects/<dir>/memory/` (Claude Code's per-project memory, 1,203
files across 43 projects, no other copy on the machine) had been skipped on
purpose since 2026-09-30 (W-20260930-A59) and copied by nothing. Asked to
back it up, the principal ruled (cc-warehouse-main Q4, option 1, plus his own
words): keep the latest copy AND every version ever seen, and "if ever a memory
file is deleted, then it should not be removed from the archive. Or for that
matter, if the entire memory folder were to be deleted, it should not be deleted
from the archive."

Layout, per project label folder: `_memory/<path>` holds the latest copy;
`_memory-history/<path>/<sha256-12><suffix>` holds every version,
content-addressed and `write_if_absent`. The latest copy is overwritten only
after the bytes it holds are in the history, and nothing deletes either tree
(R4 unchanged). Underscore names because every plain folder inside a label
folder is read as a session; `build.RESERVED_IN_LABEL` makes every walker skip
them. The sweep's memory pass is a separate pass; the source-tree walk still
prunes `memory/`, so nothing in it is ever read as a session.

The label comes from the catalog, never from the dir's encoded name (which
derives a wrong label for 42 of 43): first the rows found by the dir's
transcript stems, then, for a dir whose transcripts are gone, the rows whose
recorded `cwd` encodes to the dir name. A dir the catalog does not know goes
under `_not-sessions/memory/<dir>/`, never a guessed label (R5). Two dirs that
share a label (a renamed project) would overwrite each other's latest copy, so
the one with the most sessions keeps `_memory/` and each other gets
`_memory/_from-<dir>/`. Config key `archive_project_memory`, default on.

Found by the first real back-fill and fixed the same day: `store.atomic_write`
named a temp file `.<name>.<rand>.tmp`, so a target named `_index.md` got
`._index.md...`, a name Samba on the archive share refuses (it keeps `._` for
macOS metadata). A name starting with `_` now gets `.ccw` in front.

### 2026-11-28 - a share mounted only for the sweep: marker per folder, owed builds, heartbeat

Context: the design for running `ccw` on every machine (one archive root per machine
on a network share, mounted only while its sweep runs, an empty mount point in
between). Three decisions, made by the job that built them and agreed with the
principal's main session before the build; the principal's standing instruction for
the evening was to take the recommended option.

1. **The marker is re-checked when each folder is made, not only once per item.**
   `RootGuard` already checked before every writing item; the gap was the item in
   flight, because every writer used `mkdir(parents=True)` and so could recreate a
   vanished root or write into a bare mount point. All archive writers now make folders
   through `archive.make_folder` / `make_below`. The check applies to a root that
   `root_problem` has passed in this process; every writing entry point passes one first
   (`require_root`, the companions child's own check, `RootGuard`), so production is
   covered and unit callers on bare temp folders keep the old behaviour. Rejected:
   checking every caller unconditionally, which would have meant marking roots in 24
   test files for no change in production.
2. **A refused hook capture is owed to the archive, and the sweep pays it.** Two local
   files with one writer each: `archive-owed.json` (the newest refusal, written by the
   capture path after its catalog row exists, under a short lock, max of old and new)
   and `archive-built.json` (the start of the last sweep build that ran and kept its
   root). Owed while the newest refusal is later, or while no build was ever recorded,
   so a catalog filled before this existed is filed once. The sweep files each owed
   head's JSONL during its session pass so sub-agents nest under their parent. Rejected:
   building on every sweep with an archive (the build's walk of every folder is most of a
   night's cost on the share), and scanning `capture.jsonl` for refusals (large, parsed
   every night). A build with a failed head is still recorded: the failure is counted in
   the heartbeat's `unfiled` and retried by `ccw repair`, so one bad head cannot make
   every night an owed night.
3. **A heartbeat after every sweep that kept its root**, on the share and locally, with
   a key set fixed as a contract with `ccw doctor` (CHANGELOG, Unreleased). The share
   copy is written only while the marker is there; a failed share write never fails the
   sweep. `machine` is the host name because no config key names a machine.

Evidence: `tests/test_sweep_share_side.py` (36 tests; the in-flight and owed-parent tests
fail against a mutant with the old `mkdir`); full suite on the 3090, 4 shards. An
independent review found 7 issues, 6 fixed before landing, 1 deferred as an engage idea.

### 2026-11-28 - "share away" in `ccw doctor`, and the render child on an away share

Context: the same every-machine design. Between sweeps a box's archive root is an empty
mount point with no marker; the hook keeps each session in the vault and the next sweep
files it. Before this, doctor failed three blocking lines (`archive root`, `desync`,
`unreadable`) at every session start there, and the render child notified an error and
wrote no local pages at every session end. Decided by the job that built it
(cc-warehouse-main-share-away), agreed with the principal's main session before the
build; red-team points R2, R8, R9 and R20 folded in; the principal's standing instruction
for the evening was to take the recommended option.

1. **"Share away" is one narrow shape**, `doctor.is_share_away`: `archive_root` set,
   `keep_objects` true, no marker, and the root absent or an EMPTY folder. Everything else
   `root_problem` refuses keeps its FAIL: the vault off (nothing else holds the sessions),
   a non-empty unmarked folder (a real tree that needs `--init`), a bad marker or zone,
   and a warehouse overlap. The render child shares the same predicate (R9 of section 14:
   one function for the diagnosis and the behaviour). Rejected: treating every refusal
   with the vault on as share away, which would have silenced a wrong-zone marker.
2. **The clock is the last share write, read from the LOCAL heartbeat**:
   `share_written_at` when present, else `at` when `share` is "written"; no heartbeat or
   no proof is a FAIL. The threshold is a config key, `share_away_days`, default 3 (two
   missed daily sweeps; well inside the 7-day soak and the 14-day snapshot keep), because a
   laptop that waits at home while its owner travels is away for longer. Rejected: a fixed
   3 days (cc-warehouse-main, relaying the principal's "home only" answer for the laptop).
3. **What doctor says while away:** an ok line naming the captures refused since the last
   share write (keyed by payload hash, so it says "capture(s)", not sessions) and the
   heartbeat's `unfiled`, which never changes the verdict; `desync` and `unreadable` are
   not checked, since nothing is mounted to check. The FAIL line never carries
   `root_problem`'s `--init` hint (R9 of the red team): an agent following it would adopt
   the empty mount point as an archive and fork the tree.
4. **The render child on an away share** writes the local projection, skips the archive
   mirror, logs one `info` line and exits 0 with no error notification (red-team R2). With
   `keep_projections` false it writes nothing and logs no `render-done`, since doctor
   reads that line as the pipeline finishing. The next sweep's build files the archive
   copy (`build._head_is_current` is false for a missing folder).

Evidence: `tests/test_doctor_share_away.py`, including the real hook's `main()` fed a
real share-away report, and the real `sweep.write_heartbeat` mounted then unreachable.
Full suite on the 3090, 4 shards. An independent review found 0 serious and 6 smaller
issues, all fixed; its test for a non-object log line found the same defect in 6 older
doctor readers, now one helper (`_json_object`).

### 2026-11-29 - the post-sweep build re-hashes only folders a writer marked

Ruling: Gavin, cc-warehouse a07bfcf0 Q1: A ("Dig now: a job session finds out whether
the import rewrites complete folders, and fixes it if so"), with the starter
cc-warehouse-main's 5 conditions. Record: cc-warehouse #8701.

Measured (29 Nov 2026, read-only, on the real share over Wi-Fi): `folder_is_current`
cost 301 ms a folder (38 sampled) and 848 ms (77 sampled, profiled); 57% was
`kept_subagent_records` re-reading and hashing every sub-agent JSONL, 33% was
`companion_records` re-reading every companion file. The post-sweep build ran it on all
~34,000 heads: 3 to 8 hours of a night. Nights with nothing stored skip the build and
took 4 h 12 min to 4 h 19 min; nights that built took 8 h 48 min and 11 h 50 min.

Decision:
1. Each writer that adds or changes what the deep check re-hashes (`write_subagent`,
   `write_companion_file`, `copy_companion_dir`, `write_prompts`, `write_custom_title`)
   marks its folder in `<archive>/_not-sessions/dirty-folders/<day>/`. A fence test
   fails when a new public `write_*`/`copy_*` in archive.py is not classified.
2. The sweep-triggered build passes `archive.dirty_folders` to `build.build`; an
   unmarked folder gets `folder_is_current(deep=False)`, which skips only the sub-agent
   and companion re-hash. The source hash, options, renderer version, five files,
   prompts and title are still checked.
3. R4 holds: no marker is ever deleted. The build records its START time in
   `archive-checked.json`; a marker counts while newer than that minus one day, so a
   hook mark made during a build survives it.
4. R5 holds: no record, a malformed marker or record, or a `mark-failed` line in
   capture.jsonl since the last check gives None, the full check on every head. A failed
   mark never fails the write it follows; it is logged (F7).
5. Markers live in the archive, not the warehouse folder, so every machine's writers
   mark the same place with no plumbing.

Rejected: a local hash cache keyed on path, size and mtime (it trusts stat to say the
bytes are unchanged, F1's ground); a list cleared after each build (a race with the hook,
and a delete under R4). Left open: the sweep's own sub-agent read-back (backlog 28.30).
Known limit: a writer older than this change (a box still on 0.1.5) writing into a
folder another machine builds leaves no mark; the weekly `ccw archive --verify` and any
hand-run `ccw build` still check everything.

## 16. Version cut (from BRAINSTORM, restated as the build order)

v1: store + catalog + registry, hook + sweep, 4-file render, notify (+webhooks),
migrate + retire, relocate, share static site, status/verify, config. v1.1: FTS5 +
`ccw search` (session AND message hits) + HTML archive search + `ccw import`/inbox.
v1.2: `ccw mcp` (search, get-session, list-projects, stats). Later per BRAINSTORM.
v1.1 opens with the flag-group slices 14-17 (section 15 entry, 2026-08-01) before
FTS5/search/import.

**2026-09-13, ticket 43: the SessionEnd wrapper logs BEFORE it reads stdin, and a
missing log line no longer means what the code claimed it meant.** `ccw-hook.py`
wrote its first line (`started`, ticket 37 part B) only after `sys.stdin.read()`.
That read blocks until Claude Code closes the pipe and has no ceiling, while spawn
plus the whole module-scope import set is 30 ms and bounded (measured; a second
session measured 40 ms with a method that also wraps shell and spawn, and the
disagreement is recorded unresolved in the ticket). So the read was the only
unbounded step ahead of the first write, and a hook killed inside it left nothing
anywhere.

Live case: session 5c652174 (2026-09-12) has ZERO lines in `ccw-hook.log`, while a
sibling SessionEnd hook recorded the same event 181 ms after exit and a
`claude --debug` trace shows all seven SessionEnd hooks dispatching in PARALLEL
inside ~700 ms. Six accounted for, ours silent.

THE DECISION: `report("dispatched", "")` runs first in `main()`. It carries no
session id by construction, because the id is on stdin and reading it would put the
line back behind the wait it exists to survive. Pair it with the SessionEnd event by
proximity, not by id.

TWO THINGS DECLINED, both on measurement rather than taste. Deferring the heavy
imports into their functions saves ~15 ms of an already-bounded window and was
dropped. A shell wrapper in `hooks.json` logging before python exists would close
the last ~10-20 ms too, and was dropped as a new moving part for a bounded
remainder; revisit only if a recurrence still lands in the dark.

NO NEW ALARM WAS ADDED, and that is the part worth remembering. The proposal was to
alarm on a `started` with no `ok`. Reading the code first showed
`doctor._dispatch_gap` already asks the 5c652174 question and `ccw repair` already
logs the other shape to `capture.jsonl`. Two sessions had argued the sequencing of a
check that already existed. The narrow question "does anything consume this signal"
was never widened to "is this topic already covered", which is the failure this
project's own standing lesson names.

CORRECTED IN PASSING: `_dispatch_gap`'s docstring asserted a missing `started` line
"means Claude Code never invoked the hook for it at all". It could not have known
that, for exactly the reason above. It now says the hook never reached its first log
write, and that the two cases stay indistinguishable until enough log history
carries a `dispatched` line.

**2026-09-28, ticket 44: `archive_root` may live on a network share; `root` may
not; and an archive root must announce itself.** The principal wants the 18 GB
archive on the SMB share at `/Volumes/mac` to free this Mac Mini's disk (11 GB free).
Four audit helpers measured the share and the code; the conductor re-checked every
load-bearing claim. The names are safe (0 case, Unicode, length or reserved-word
hazards across 229k files) and the writers are safe (`os.replace` with a same-dir
tmp file, no hard links, no mtime skips). Two things are not: `store.acquire_lock`
publishes locks with `os.link`, which the share refuses outright (errno 45, 200 of
200), and SQLite commits cost 0.26 s there. So `root` (catalog, locks, logs) STAYS
LOCAL and only `archive_root` moves. The two keys were already independent.

THE DECISION WITH TEETH: an archive root carries a marker file, `_archive-root.json`,
holding the pinned `archive_timezone`, and every writer refuses when it is absent
or names a different zone. Today nothing checks that `archive_root` is the tree it
was configured as: a leftover empty mount directory would let the hook `mkdir` the
tree onto the boot disk and fork the archive with no signal but doctor's `overdue`
line. The marker turns that into a named refusal (R10, R14), and it also closes an
older gap the config file only warned about in prose: a zone change now refuses
instead of naming every new session in a second zone beside the old ones.
`ccw archive --to X --init` is the one way a marker is created.

DOCTOR STOPS WALKING THE ARCHIVE. It walked the whole tree three times per run
(292k filesystem calls, 8 s local, an estimated 15 to 40 min on the share against a
55 s hook budget). The archived set and the recency sample now come from the
catalog, and the existing 25-folder verify is the honesty control on the catalog.
R12 holds: the anchors are payload timestamps, never mtimes. A test fixes the
call count independent of tree size, so the walk cannot creep back.

ACCEPTED, NOT FIXED: the daily sweep's build re-hashes every companion file and is
expected to run 2 to 2.5 h on the share instead of 40 min. Measure it for a week
before deciding; an incremental sweep is a separate ticket if the number hurts.

NOT A BACKUP STORY. The share is a single disk with server backups parked by the
principal (Network_Plan, 2026-09-17), the SanDisk copy is not to be touched, and
the old local tree stays frozen until he deletes it himself. Recorded so nobody
later reads "the archive is on the server" as "the archive is backed up".

**2026-09-29, W-20260929-A59: copy, then render.** The hook spawned the detached
render child and the detached companions child at the same moment, and the render
child's manifest lists the session folder's companion dirs as they stand when it
runs. Live on 2026-09-28 (session 17756a71) the manifest recorded a `file_history`
entry under the copier's own temporary name, and `ccw doctor` FAILed until the next
build; the same race delivered `custom-title.json` after the manifest on another
session. The principal chose, from three options, "copy, then render": with an
archive configured the hook spawns only the companions child, and that child spawns
the render child on every way out. Rejected: the render skipping our temporary
files (hides one symptom, the manifest can still miss late files) and the companions
child re-rendering afterwards (two renders can overwrite each other). SPEC 2.6
carries the matching AMENDED note; the principal ruled it a clarification of that
KEEP, not a reversal. Accepted costs: the render and its folder reveal land after
the copy (up to about 42 s on the share, agent-reported), and a companions child
killed outright leaves its session to the next `ccw build` or `ccw repair`. The
longer window on a re-capture is W-20260929-A62 (doctor reads it as pending inside
the grace, principal ruling option B, same day).

**2026-09-29, W-20260929-A74: doctor's desync check becomes a quick presence-and-size
screen; the hash check lives in `ccw repair`.** With the archive on the SMB share,
`ccw doctor` took 15 to 52 s (measured) against the SessionStart hook's 45 s budget,
and a timeout counts as "capture broken". Almost all of it was the 25-folder verify
reading and hashing about 118 MB over Wi-Fi (agent-reported, the slow step verified
at 16.4 s alone). The move to the share caused it, not a commit. The principal chose,
from four options, a quick screen at SessionStart (presence and recorded size, no
hashing, no parse; 7 to 15 s measured) with the full check kept in the daily `ccw
repair` and the weekly `ccw archive --verify`. Rejected: a time-budgeted full check
(coverage would depend on the network), showing yesterday's result (up to a day
stale), raising the timeout (longer waits, still exceedable). R1 gained the matching
note above; the principal approved the F1 fence's one-function exemption explicitly.
FOUND ON THE WAY, pre-existing: `ccw repair` re-rendered a folder whose file changed at
the same size, so the new manifest approved the damage (agent-reported). The principal
ruled the same day that repair re-renders only mismatches ccw explains (missing
generated files, or a payload hashing to the catalog head) and reports anything else
as still broken with an alert; the quick check merged first, that fix next.

**2026-09-29, W-20260929-A109: ticket 34's pending rule was narrowed three times; the
rulings behind each, recorded here because none had a contract entry.** Ticket 34
said a hash mismatch is real "regardless of timing" and only a missing generated
file may read as pending. Three changes the same day excuse more, each on a principal
ruling given in session 4ad4e307: (1) a60d50d, ruled at about 02:10 ("widen doctor's
exception"): under a held batch lock, a payload or prompts.jsonl mismatch whose file
is newer than the manifest reads as pending; (2) 0b0eff4, option 2 of W-20260929-A62:
with no lock, a re-capture reads as pending while its save pipeline is visibly
running (companions and render-done lines, 300 s ceiling from the last line) and only
when the payload hashes to the catalog head, so a changed file stays red; (3) the
unmerged fix-doctor-quick branch (W-20260929-A82 F1) extends the lock excuse to
repair. A wide review the same day found the lock excuse too broad (repair at 15:30
runs under the 12:30 sweep's lock, so a same-size change would never alarm) and the
lock itself trustable after its holder died (W-20260929-A84); both are being fixed
(only files written after the lock was taken are excused; an OS-released lock). The
ticket 34 principle stands for everything not listed here.

**2026-09-29, W-20260929-A84 and the combined merge integrate-0929: an OS-released lock,
and four branches landed together.** A wide review found the PID-trusting lock could
keep a dead lock alive when its PID was reused, silencing doctor's and repair's alarms
and blocking the sweep; the first fix the principal chose (valid under about 9 hours
and still a ccw process) could free the lock of a sweep still running. He re-ruled for
a lock the operating system releases on death (section 13, AMENDED note). The same day
four branches merged together after a combined trial merge with five tested joins:
fix-doctor-quick (no writer adopts an unexplained change; repair holds, restores from
~/.claude by hash, and reports through one repair-summary line), fix-startup-check (the
SessionStart check runs in the background and escalates on time, with unanswered checks
never counted), fix-os-locks (this lock, and doctor's `locks` line), fix-parallel-reads
(read-only share checks in a bounded pool). Every principal ruling behind them is
recorded on its open item. Deploy hazard, accepted: old and new code do not see each
other's locks, so a reinstall happens only while `ccw doctor` reports no lock held.

**2026-10-01, W-20261001-A56: one stem rule for sessions with no `sessionId`.** The capture
hook and the sweep named such a folder `<stamp>_session/` (a defaulted `fallback_stem`),
while every reader looked for `<stamp>_session-<short>/`. The vault hid the mismatch until
`keep_objects = false` (ticket 27.3), and the first VISIBLE uuid-less heads (8 `claude -p`
captures, 2026-09-30) then failed every build. Decided: `build.session_stem(uuid, short)`
is the one derivation, and `fallback_stem` has no default on any naming function, so
pyright strict refuses a caller that forgets it. Doctor's `overdue` now decides
"captured" by payload hash, not file name (F4), and a new `unreadable` line names a
visible head that is not at its reader path. The principal ruled to RENAME the 12
existing folders (2026-10-01) and confirmed on 2026-10-02 that this replaces his
2026-09-30 ruling "(4) leave the 8 `<stamp>_session` folders" (W-20260930-A59), which
the session had not shown him first. Record of the renames:
`~/cc-warehouse-data/logs/rename-uuidless-20261001.json`. Backlog 28.29.

**2026-10-01, W-20261001-A65: the SessionEnd hook no longer does the capture itself.**
Measured on Claude Code 2.1.286: a PLUGIN hook's `timeout` does not raise Claude Code's
exit budget (1.5 s, or the largest settings-file SessionEnd timeout, 10 s in pj sessions),
and the cut is SIGTERM to the hook's process group. Decided (principal: "Measure, then
detach"): the wrapper logs `started` (now with the SessionEnd `reason`) and hands
`ccw hook` to a runner in its own session with stdio on DEVNULL, then returns. This
relaxes slice 19k's "durable before the hook returns": durability now rests on the
transcript staying in `~/.claude` (nothing is ever deleted there) plus the daily sweep,
the same backstop a killed hook always had. Ticket 43, 2026-10-01 section.

**2026-10-02, W-20260930-A59: what counts as a session.** A `.jsonl` is a session when it
carries user and assistant message lines, and never when it sits under a project's
`memory/` subtree; `ccw sweep` and `ccw import` must apply the same test. The 2026-09-30
guard "never catalog a no-uuid payload while the vault is off" is withdrawn: since
W-20261001-A56 the archive holds those bytes at the reader's path. Not built yet.

**2026-10-02, W-20261002-A72: a vanished archive root pauses a sweep instead of failing
it.** The root marker check (ticket 44a) ran once, at entry, so a share that dropped for
three minutes in a seven-hour sweep failed 767 items. Decided (principal, 2026-10-02:
"Wait, then carry on"): the sweep pauses, re-checks every 30 s for up to 15 min, then
carries on; if the root does not return it stops with ONE line. Design: one helper,
`archive.wait_for_root`, decides "is the root back" with `root_problem` and nothing else
(R9), so a bare mount point or another zone's marker is waited on like a missing
directory. `archive.RootGuard` applies it per item: a check before every item that writes
into the archive (never for `skipped_unchanged`), and after a failed item a wait plus one
retry ONLY when the root is gone at that moment; with the root proven the failure is the
item's own (R10). A stop is one `archive-root-lost` outcome naming when the root was
lost, the problem, and the items not attempted in the pass it stopped in plus the passes
that never ran; the lock is released by the existing `finally`. The 30 s and 15 min are
module constants, not config keys. The sweep-triggered build takes the same guard per head
it is about to write and re-takes a currency check made stale by a pause; `ccw build`,
`ccw import` and the hook are unchanged. Known limit: a root that drops and returns
within one item, before the item raises, leaves that item an ordinary failure for the
next sweep, and with `keep_objects = true` an archive refusal inside a capture is logged,
not raised, so only the pre-item check covers it.

**2026-10-10, W-20261010-A12: every scheduled job logs its start, end, time and work.**
Decided (principal, 2026-10-10, cc-warehouse-main Q9 v2, Q10, Q11 and three rulings in
the build session). (a) `ccw sweep`, `ccw repair` and `ccw archive` each write a
`<verb>-started` record to `logs/capture.jsonl` before any work and a run summary with
`elapsed_ms` and the work counts after, so a run that dies is a start with no summary. The
pinned readers keep matching: the `sweep: N items` prefix, and `repair-summary`'s status,
`open_refusals` and `oldest_refusal_at` (it gains `checked`, `fixed`, `still_broken`,
`held`, `pending`). (b) This REVERSES the 2026-09-09 ticket 42 #2 entry above for
`ccw archive`: a build run now appends exactly those two lines to the warehouse's log. The
"build BESIDE" contract otherwise stands, still pinned for every other path under
`config.root`, and `--verify`/`--init` still write nothing. (c) Each job prints ONE dated
line as it ends (12-hour time in `archive_timezone`, the summary, how long it took), and
`--quiet` now keeps that one line, reversing "a quiet run's log stays empty when it
worked": the job logs stack runs with no timestamps, and a dated line per run is what
makes them readable. (d) The start-up hook caps a sweep that FINISHED with failed items at
WARNING, never spoken; a job that cannot run keeps the full ladder. Its job line names the
log from `launchctl print`'s `stdout path`, never a fixed folder. (e) No version bump:
`renderer_version` is the package version and a bump re-renders ~30k folders.

**2026-10-10, W-20261010-A12 follow-up: what five reviewers found, and the rulings.**
Five review agents probed 71d5aec in scratch copies. Decided (principal, same day): (a)
the WARNING cap softens ONLY a sweep that really ran: exit 1, its newest run summary a
finished run (never `sweep: refused: ...`, a `; stopped:` run or a crash), finished within
26 h; while launchctl says the sweep is running, the last finished run still explains the
previous exit code. A sweep refused for a missing archive root now logs
`sweep: refused: ...`, not `1 items, 0 stored, 1 failed`, which had capped the likeliest
real outage. (b) Every refused or crashed run of all three jobs leaves a start, a
`refused: ` or `crashed: ` end record and the dated line; repair and archive now write
their start BEFORE the archive-root check. A hard kill still leaves only the start. (c)
`ccw doctor` gains never-blocking `repair` and `archive` lines from the same pairing as
`sweep` (`doctor._job_unfinished`). CORRECTION to the entry above, item (b): an archive
build run appends its start and summary, but it already appended a `writer-held` line per
folder it holds for repair, and takes and removes its lock file under `locks/`; "exactly
two lines" was wrong. Left open (open-items): doctor's pairing can read a killed run as
finished when a refused run lands between its start and now; the companion repo's
committed job logs now change every day.

**2026-10-11, W-20260930-A59: what counts as a session, ruled again after a re-measure.**
REPLACES the first half of the 2026-10-02 entry above ("user and assistant message
lines"). A re-measure of the live source tree, through the sweep's own walk and with a
known session and the 8 known `memory/` files as controls, found 27,085 files: 8,396 with
user and assistant lines, 18,239 with user lines only, 430 stubs with neither, 8 under
`memory/`, 12 with no session id. The user-only files were read on 2026-10-03 as sessions
typed into and never answered; 18,019 of them are background `sdk-cli` calls from
scripts and hooks, 220 are interactive. Decided (principal, cc-warehouse-main Q3 v2: 1):
the test stays `archive.is_session` (a session id, not a sub-agent), and nothing under
`<project-key>/memory/` is a session. Only the 8 change; everything archived today still
is. Built as one prune in `sweep._walk_source` (`sweep.is_project_memory`, keyed on
`sidecars.MEMORY_DIR`), so status, doctor and reconcile, which read the tree only
through it, change with it; an oracle fence names every tree walk in `src/`.
`ccw import` already classifies by `is_session` and walks an operator-named tree, so it
needed no change. The 2026-09-30 guards (a) build-skip and (b) capture-refusal are
dropped: (b) was withdrawn above, and (a) has no remaining trigger since W-20261001-A56.
Not covered here: the sweep still catalogs a walked file with no session id (the
workflow journals), which is W-20261001-A58.

**2026-10-11, W-20260930-A59 follow-up: what four red-team reviewers found.** Four
review agents (contrarian, blast radius, edge cases, real data read-only) probed 23b3d47.
Real data: only the 8 `memory/` paths leave the walk; every `ccw doctor` check and the
reconcile result are identical old and new, so the 8 kept rows cannot trip `ccw repair`'s
unrecoverable alert. Fixed: (a) the skip counted depth from the walk root only, so
`ccw sweep --source <one project dir>` or `--source ~/.claude` walked `memory/` again;
`sweep.is_project_memory` now also anchors on the default source tree. (b) CORRECTION to
the entry above: `ccw import` and `ccw migrate` DID need a change. Their walk
(`migrate.walk_jsonl`) now prunes the same folder and reports it as pruned; a
`memory/` file carrying a `sessionId` would otherwise have imported as a session, and
`ccw migrate` captures every walked file unclassified. (c) The fence now also catches a
recursive `glob("**...")`; it still cannot see a hand-rolled `scandir`/`iterdir`
recursion, so "names every tree walk" means every `walk`, `rglob` and `**` glob. Also
clarified: the 8 carry snake-case `session_id`, so `archive.is_session` already says no
to them; they were cataloged only because the sweep does not apply `is_session` to what
it walks (W-20261001-A58). Filed, not fixed: the sidecar planner reads a `--source`
walk root at another level as a projects tree; a uuid-named, `sessionId`-less file under
`memory/` that was cataloged and then errored could read as unrecoverable; `ccw repair`
mis-resolves a uuid-less `_session-<short>` folder.

**2026-10-11, W-20261011-A01/A02/A03: the three side findings of the A59 review, fixed.**
Built at the principal's word (cc-warehouse-main Q6: fix all three before pushing).
(A01) The stranded-sidecar pass took the walk root's children as project dirs, so
`ccw sweep --source <one project dir>` copied that project's own `memory/WORK` into
`_not-sessions/stranded-sidecars/`, and `--source ~/.claude` planned every project dir as
stranded. New `sweep.project_dirs` reads the root at its real level inside or above the
default source tree, and the old way only for a tree elsewhere; `ccw status` lost its
private copy and reads the same helper (R9). (A02) `ccw repair` read a uuid-less folder's
`session-<short>` stem as a uuid, found no row and exited 1. New `build.short_from_stem`,
the inverse of `build.session_stem`, lets it resolve such a folder through its short; a
uuid-less payload has no versions, so its one row is its head. (A03) The memory/ skip
answers "what is a session to capture", but reconcile asks "is this transcript still on
disk". A cataloged, uuid-named file under `memory/` with a capture error naming it would
have been announced unrecoverable while present. `sweep.source_transcripts` gains
`include_project_memory`, which only reconcile passes; every capture path keeps the skip.
Real data, read-only, after the change: 411 project dirs (identical), 42 stranded sidecar
dirs (matching `ccw doctor`), 22 reconcile findings (identical).

**2026-10-15, W-20261015-A01 (engage #1470): `ccw sweep` walks a list of Claude homes.**
Decided (principal, cc-warehouse-main Q2: 1). A second Claude Code home (`CLAUDE_CONFIG_DIR`,
on this machine `~/.claude_v2`, makeitso's) writes its own `projects/`. The hook is not
registered there and the sweep walked only `~/.claude/projects`, so 0 of its 59 sessions
were cataloged (control-proven) until a hand-run `ccw sweep --source ~/.claude_v2/projects`
on 2026-10-14 (59 stored, 0 failed, 51 min; 21 hidden by design). The frozen key map gains
one top-level key, `extra_sources`, a list of projects folders a plain `ccw sweep` (and
`--dry-run`) walks after the default; `--source` still means one folder. Each folder is a
full `sweep.sweep` under its own lock (its parent supplies history and file-history, as
`--source` already did), and the sweep-triggered build runs ONCE after all of them,
because the build's check of every archive folder is most of a night's cost on the share.
A lock refusal or a lost root ends the walk. Rejected: a second nightly job (that build
cost twice a night), a weekly sweep (a week's lag), and the capture plugin in the second
home (it conflicts with makeitso's clean-start rule, per engage-main). Not covered, and
left open under #1470: ccstats and cc-push, which also read only `~/.claude/projects`;
and `ccw doctor`'s `Uncaptured` count, which still counts the default home only.

**2026-11-22, record #1646: page drawing gets its own version.** Decided (principal,
cc-warehouse-main Q8: A: "Give page drawing its own version number, changed only when pages
change; a new release then redraws nothing."). Ticket 30 stamped each manifest's
`renderer_version` with `cc_warehouse.__version__`, chosen then because a stamp nobody has
to bump cannot be forgotten. The cost: every release made every archive folder stale, and
on the network drive a full redraw is most of a night. The stamp is now
`render_version.RENDER_VERSION`, a literal in its own leaf module, read by
`render.build_manifest` and compared by `archive.folder_is_current`/`pages_are_current`.
The manifest key keeps its name, so no format change. It starts at "0.1.4": the installed
frozen `ccw` is 0.1.4 and its `render.py` is byte-identical to master's (diffed
2026-11-22), so every live folder's stamp still matches and nothing redraws. The
forgetting risk ticket 30 avoided is handled by a fence, `tests/test_render_version.py`:
a pinned sha256 over the matrix anchor's four files plus its manifest minus
`renderer_version`, recorded with the number; output moving while the number stays fails
the suite. Built on the existing anchor rather than a second golden (cc-warehouse-main's
review), so there is one place to re-record. Limit: the fence sees only what the anchor
exercises at default options; manifest keys `archive.py` adds (sub-agents, sidecars,
prompts) are outside it and still need a hand bump. `__version__` stays for
`ccw --version` only. KNOWN, NOT CHANGED: commits after v0.1.4 that changed page output
(for example ticket 28.11's opt-in sub-agent pages) never triggered a redraw, because the
package version did not move. The new number keeps that state; it does not fix past drift.

### 2026-12-09 - model-calls/ and precompact.json archived; one alert per unknown name

Ruling: Gavin, cc-warehouse 4b728579 Q1: A ("A job session adds both copiers, the 12
tests, the once-per-name notification and the duplicate-folder fix. Tests run on the
3090, a sub-agent checks the work, then ccw is reinstalled on this Mac."). Record:
cc-warehouse #10228.

Measured (9 Dec 2026, read-only, this Mac): Claude Code 2.1.339 wrote 17
`<uuid>/subagents/model-calls/calls.jsonl.record` (9,829 to 40,523 bytes, the only child
of `model-calls/`) and 2 `<uuid>/precompact.json`; 0 on the other two machines. Each
record holds 3 JSONL lines per model call (an attachment `sent`, a `type:user isMeta`
prompt, an attachment `came`), every line `agentId: "model-calls"`, appended during a
live session. `precompact.json` is a compaction computed and not yet applied, rewritten
through `precompact.json.tmp` and removed once applied. The ticket 38 notice pinged once
for each of 17 sessions about the one new name.

Decision:
1. `model-calls/` is copied to `<session folder>/model-calls/`, NEVER under the
   archive's `subagents/`: its lines would read as a sub-agent to `archive.is_subagent`.
   Copy rule: absent is written, equal is unchanged, a longer file whose first <archived
   bytes> hash to the archived copy replaces it (the sub-agent growth rule, R1: the hash
   decides), anything else is refused, kept and reported (R5, F6).
2. `precompact.json`: the latest beside the transcript (`write_if_changed`) and every
   distinct version under `precompact-history/<sha12>.json` (`write_if_absent`, the
   `_memory-history` pattern). Bytes that do not parse as JSON are skipped until a later
   pass. `precompact.json.tmp` joins `sidecars.IGNORED`.
3. Neither has a manifest key, so neither moves `renderer_version` or makes a folder
   stale (the 2026-11-02 classifier precedent). Both writers are classified as not
   changing what the deep check re-hashes.
4. A fence one level down: every non-`agent-` alternative of
   `sidecars.SUBAGENT_CHILD_PATTERN` is in `SUBAGENT_CHILD_DIRS` and has a copier in
   `archive.SUBAGENT_CHILD_COPIERS`. Accepting a name silences its alert, so it happens
   only with copying it. Any other child of `model-calls/` is reported as
   `model-calls/<name>`.
5. Ruling (e) narrowed on the interrupt only: an unknown NAME alerts once across all
   sessions (`sidecar-alerted.json` in the warehouse folder, starting empty, claimed only
   while desktop alerts are on, so turning them on later still alerts). The
   per-folder notice and the per-session audit-log line are unchanged; a refusal still
   alerts per session notice change.
6. The sweep's sidecar pass writes into every label folder the catalog files a session
   under, not the first (`LIMIT 1`); the second folder kept a stale notice.
7. `ccw share` renders from the payload and never mirrors a folder; a test pins that
   neither file nor its text reaches a share.
8. The hook's and the sweep's sub-agent walks prune `subagents/model-calls/`, so a
   renamed `calls.jsonl` there is never a sub-agent. `ccw import --from` is not pruned:
   it reads trees from before this file existed.
9. KNOWN, NOT CHANGED: a session with TWO source `<uuid>/` dirs in two project dirs
   would have each written into every label folder, so `precompact.json` would alternate
   and a second record would be refused. Measured 9 Dec: both live 2-label sessions have
   one source dir each. The known-stranded pass still writes one folder per uuid.

### 2026-12-10 - `ccw search`: one read-only search over several machines' archives

Ruling: Gavin, Network_Plan 032ec1a4 Q27.2: A ("One place to find any session from any
machine"), and "ok. get on with it" (cc-warehouse 4b728579, 9 Dec). Design agreed by
cc-warehouse-main 10 Dec with 4 changes (catalog keys on the local root; hidden sessions
behind `--all`; never read the local root while the sweep runs; stop above about 2 GB).
Record: cc-warehouse #8549. This delivers BRAINSTORM v1.1's "FTS5 search projection" and
`ccw search` (section 7's v1.1 row), widened to several archive roots; no contract change.

Measured (10 Dec 2026, read-only): archive folders: this Mac 35,748, mlbox 5,111,
codebox 40, adminmbp 4. The Mac's catalog heads hold 15.9 GiB of JSONL. The 3 box roots
(5,155 folders, 788 MiB of JSONL) made a 55.6 MB index: about 7% of the JSONL bytes. Over
SMB a read costs one round trip per file: 17.6 min serial, 7.7 min through the read pool,
54 s for an update with nothing changed. A search answers in 0.1 to 0.25 s.

Decision:
1. The index is `<root>/search.sqlite`, an FTS5 table (`unicode61`, diacritics removed)
   plus a session table and a message-to-session map. It is a disposable projection: every
   row comes from an archive root, and `--update --rebuild` makes it again. A fresh index
   is built in `search.sqlite.tmp` (one fixed name; the update holds `locks/search`),
   compacted (FTS `optimize`, VACUUM) and moved into place with os.replace (R2). Later
   updates replace one session per transaction, as the catalog does.
2. What is indexed: user prompts, assistant text blocks, and the session title, read from
   the session JSONL. Not tool calls or tool output (most of the bytes), not sub-agents.
   Not transcript.md: hidden sessions have none, and a machine with keep_projections=false
   has none at all.
3. Roots are `[search.roots.<machine>]` tables (`path`, optional `mount`); with none, the
   one root is `archive_root`, named by the short host name. The table name is the machine
   printed in every hit. A machine whose table is removed loses its rows at the next
   update, so a renamed root is never listed twice.
4. Archive roots are only ever READ (R1, F9). Change detection is the JSONL's size and
   modification time, not its hash: hashing every payload on every update would read the
   whole archive over SMB each time. KNOWN, NOT CHANGED: a JSONL rewritten to the same size
   with its mtime kept is not re-read until `--update --rebuild`. Acceptable because the
   index is disposable and the archive grows by append.
5. A root without `_archive-root.json` is "not reachable": named at the update (exit 1),
   its rows kept (through `--rebuild` too), and every search prints a note with the time
   its rows date from. A root with a `mount` URL is mounted with macOS `mount volume`
   (Keychain login), and exactly the mount points that appeared under /Volumes during that
   call are unmounted afterwards: a share already mounted is never unmounted, and one
   mounted under another name is never left behind.
6. This machine's own root is skipped, with a message and exit 1, while `ccw sweep` holds
   its lock. KNOWN: checked once per update; a sweep starting mid-read can make a folder
   read half-written, which is reported as FAILED and read again next time.
7. Keys: a hit on this machine's own root prints the catalog's `s:` key (with its
   collision extension), so `ccw render --session` takes it; a hit from another machine
   prints the first 12 hex of its JSONL's sha256 (section 2's base rule; no catalog there).
8. Plain words: each is quoted as an FTS5 phrase, so punctuation and FTS keywords match as
   text; a word with no letter or digit is dropped. A session matches when every word
   appears somewhere in it; `--messages` needs every word in one message. `--fts` passes
   raw FTS5 syntax per message; a syntax error is a plain `Error:`, exit 2. `--since` and
   `--until` use the CLI's one window definition (R9). Hidden sessions are indexed,
   marked `[hidden]`, and listed only with `--all`.
9. Grouping and `--project` use the folder label: a registry id is per machine, and the
   label is the one name all machines' folders share (R3 confines labels to presentation;
   here it is the presentation of another machine's tree).
10. Out of scope: client-side HTML search, other sources, tool output, sub-agents,
   embeddings. Nothing schedules `--update`; that is undecided.
11. Reviewed by an independent sub-agent before release: 2 real bugs (a punctuation-only
   word emptied a session search; a removed machine's rows stayed forever) and the mount
   bookkeeping were fixed, each with a test; the rest is items 4 and 6 above.
12. Amended the same night from the first live run (0.1.9). Each ARGUMENT is one FTS5
   phrase: the shell already groups a quoted phrase, and splitting it into loose words
   let long sessions full of "of" and "4" outrank the one session holding it (measured on
   the real index). Separate arguments are each required anywhere in the session. And an
   unmount is tried up to 6 times, 5 s apart, and succeeds only when the mount point is
   gone: after a long read, `diskutil unmount` failed for 2 of 3 shares and one that
   reported success stayed mounted, while the same unmounts succeeded minutes later.
13. Amended 10 Dec 2026 (0.1.11), from the first run over the Mac's own archive (36,066
   folders read in 2 h 28 min; index 834 MB with every root, under the starter's 2 GB
   line). The local root is skipped while ANY batch lock is held (doctor's
   `_BATCH_LOCK_NAMES`), because the sweep job's archive build runs under "build" after
   "sweep" is released. System tools are called by absolute path, since a PATH without
   /usr/sbin made every unmount fail, and a failed unmount is never reported as done.
14. Amended 10 Dec 2026 (0.1.12), on Gavin's point relayed by cc-warehouse-main (one
   project worked on several machines; none a subset of another). Rows stay keyed by
   (machine, folder), so no machine's copy hides another's (checked on the real index: 0
   uuids and 0 keys on 2 or more machines). A label carries each machine's path prefix,
   so `--project NAME` matches a label equal to NAME or ending in `-NAME`, LIKE
   wildcards in NAME matched as text, and the footer names every label it matched.


### 2026-12-17 - with no vault, only a version whose bytes are stored is the head

Ruling: the principal, 17 Dec 2026, option A: "Only a version whose bytes are stored can
become current." Record #11437. It amends ticket 29 mechanism 1 (2026-08-20) for
`keep_objects = false` only.

**What happened.** A tool trimmed about 4,600 transcripts in place. Each trimmed copy is a
new hash with the same `last_ts` and fewer bytes. The archive refused it (replace-if-larger)
and with the vault retired nothing else holds its bytes, but head selection broke the
`last_ts` tie on the newest insert. The 17 Dec sweep's build failed 4,551 sessions with "no
bytes ... in the vault", all of that one shape. No data was lost: the archive kept every
full copy.

**The rule.** `build.head_rank_cte(config)` is the one owner of "which row is the head"
(R9), used by build, render, share, sweep, repair, doctor and search. With
`keep_objects = false` it ranks stored rows ahead of the rest, then by recency as before.
With the vault on, every row's bytes are stored and nothing changes.

**How "stored" is known: from the catalog, without reading the archive.** The archive holds
one payload per folder, and every JSONL writer replaces only with a strictly larger one, so
the stored row is the folder's largest, the first captured on a tie. A folder is label +
start to the second + uuid, the parts `archive_dir` names. Rejected: opening or statting
each folder, which costs a network round trip per head at every query.

**The limit, named.** "Largest row = stored" assumes that row's archive write landed. When
the share was away at capture (an owed build), the rule can name a row not in the archive
yet. The read still verifies the hash and refuses (`archive.read_payload`), so the outcome
is a named failure, as before this entry, never the wrong bytes.

**Unchanged:** `catalog.add_session`, `catalog.latest_version` and the `supersedes` column,
which record insertion order; every catalog row, the refused copies included, as history.
The build's mid-run re-check now asks the head rule (`build.current_hash`) instead of
`latest_version`, or it would call each restored head superseded. `ccw repair` renders the
head instead of the newest capture. `ccw render --session` on a refused copy is the
existing silent no-op for a non-head. Tests: `tests/test_stored_head.py`.

### 2026-12-22 - the parser and the full verify hold one line, not one file

**What happened.** `ccw archive --verify` was stopped at 3.37 GB on a 4 GB machine (#12213).
The parser held a payload's bytes, text, lines and entries at once, about 12 times the
file's size, and the verify read every sub-agent and side file whole, outside its budget.

**The rule.** `parser._iter_entries` is the one routing and reading path (R9), under
`parse_session`, `parse_session_blocks`, `entries_of` and `build_conversation`. It takes the
payload in blocks and yields one entry at a time. Lines are still cut where
`str.splitlines()` cuts them, never at `\n` alone: `line_count` depends on it. The full verify
feeds one read of the session file to the hash and the parser together, and hashes every
other file in blocks. No check was dropped or weakened.

**The limit, named.** The peak follows the longest line. A payload that may be one JSON
document is still read whole, because `json` cannot read one value in pieces: that is a
first line that is not JSON on its own, or a `loglines` object with nothing after it.
`build_conversation` still keeps the whole conversation, so rendering is not covered here.

**What pins it.** `tests/reference_parser.py` is 0.1.13's parser, frozen; every answer must
equal it, however the payload is cut. Tests: `tests/test_parser_streaming.py`.

### 2026-12-25 - a changed side file is kept beside the first copy, not refused

Ruling: Gavin, cc-warehouse 4c89dd3f Q1 (v2): A ("Keep both copies, for every kind of side
file"). Record: cc-warehouse #13002.

Measured (25 Dec 2026, this Mac): Claude Code rewrites `file-history/starter.json` in place
and reuses snapshot names, so the R5 refusal fired on ordinary use, with one desktop alert
per session. 9 real files (304 KB) in 2 sessions were never archived.

Decision:
1. A side file whose name already holds different bytes is written beside the first copy as
   `<stem>.<sha12><suffix>`. The first copy is never overwritten, so R5 holds, and a second
   pass finds the version there and writes nothing.
2. It covers every side file: `tool-results/`, `workflows/`, `file-history/`, `todos/`,
   `pastes/`, the stranded folders, and `model-calls/` when the change is not an append (an
   append still replaces). This narrows the refusals of tickets 38 and 39 and item 1 of the
   2026-12-09 entry. Transcripts and sub-agents keep their own rules.
3. A refusal is left for one case: the version name itself holds other bytes. It is still
   logged, noted and alerted as before.

### 2026-12-25 - bytes copied from a source are read back before they replace a copy

Record: cc-warehouse #13012. Measured (25 Dec 2026): one archived session of 224,862,628
bytes held 30,769,152 zero bytes in 117 blocks, each starting on a 16 KiB boundary. Write and
fsync had both reported success, the size was right, and an equal-size offer was refused, so
nothing could mend it. Cause: likely file-cache pages lost on their way to the network drive;
not proved.

Decision:
1. `store.atomic_write(..., check=True)` closes the temp file, opens it again past the file
   cache where the system allows it, and compares every byte with what was meant. A damaged
   one is written again, 3 tries in all, then raises; the old copy stays (R5). Every writer of
   source bytes uses it: transcripts, sub-agents, side files, the vault. Generated pages do
   not: they can be drawn again.
2. A copy that is the offered bytes with some turned to zero, and nothing else different, is
   replaced by the offer. This narrows the equal-size refusal (ticket 30, 2026-08-23) for that
   one shape, where every byte that says something is in both. Any other equal-size difference
   is still refused.
3. `ccw repair` mends the same shape for an ended session, from a source file in `~/.claude`
   that hashes to the catalog's head. A build that cannot read such a session holds its folder,
   so repair checks it even outside its 25 newest folders.
4. Every damaged write and every mended copy is one `write-fault` line in
   `logs/capture.jsonl`, with the time and the byte ranges.

The limit, named: a read past this machine's cache proves what the drive answers then, not
what its disk holds later. The weekly full verify is still the check for that.
Tests: `tests/test_checked_writes.py`.

### 2026-12-25 - three edges of side folders

Records: cc-warehouse #10256, #10257, #11539. The first two close items 8 and 9 of the
2026-12-09 entry.

1. `migrate.walk_jsonl` prunes `subagents/model-calls/` and reports it, as the hook and the
   sweep do.
2. When a session has a side folder in more than one project folder, a file ccw rewrites in
   place comes from the latest one (`sidecars.is_newest`: time written, then path). It is asked
   only when the archived copy differs, so an ordinary pass pays nothing. Every version of
   `precompact.json` is still kept. The notice lists the strangers of all of them. Measured
   25 Dec 2026: 6 of 4,945 sessions have 2 such folders, and none holds the same file twice.
3. `<id>.jsonl.zst` is a transcript for the two questions `sidecars.py` answers: is this side
   folder a stray, and is this file a stranger. ccw still cannot read one. A file added to a
   packed session's side folder after the packing is not copied until the transcript is
   unpacked. (Replaced the same day: "the side files of a packed session", below.)
Tests: `tests/test_side_folder_edges.py`.

### 2026-12-25 - `ccw holds`, proof that the archive has an exact file

Record: cc-warehouse #11586. Asked for by the weekly packing of transcripts 14 days old, which
changes them in place and must first know the archive holds the same bytes.

A yes means both files were read in full in that call: the source, because it may have grown
since the caller hashed it, and the archived copy, past the file cache, because #13012 showed a
copy whose name and size were right and whose bytes were not. Names and content only pick
which archived files to read. The caller must still see that the source has not changed
between the answer and its own write.

Not covered, so never a yes: a payload filed under `_not-sessions/`, and side files.
Tests: `tests/test_holds.py`.

### 2026-12-25 - `ccw holds --allow-missing-owner-lines`

Ruling: Gavin, cc-warehouse 4c89dd3f Q2: A ("Yes, pack them after 14 days"). Record: #11586.

claude-switcher removes `session-owner` lines from the transcripts on a machine, and the
archive keeps them, so the strict answer was no for 1,408 of 1,410 plain main sessions over
14 days old (3.5 GB, 25 Dec 2026). With the flag a line is also a yes when the archived copy,
with some session-owner lines taken out and nothing else, is the source byte for byte. The
line's shape is claude-switcher's own (4 required keys, `via` optional, all strings, no key
twice). Any other difference is a no. The strict answer stays the default, and stderr counts
the two kinds of yes apart.

### 2026-12-25 - a filed sub-agent is read back once a week, not every night

Record: cc-warehouse #8759 (backlog 28.30). Session decision, inside ticket 37's follow-up.

**What happened.** A sub-agent has no catalog row, so every sweep read every archived copy
back over the share to find it unchanged: 3,496 files, 13.7 GB, on 25 Dec 2026.

**The rule.** `filed.py` keeps a local note, `subagents-filed.json`: the sha256 of the
payload, its meta and its companions, and the copy's path, size and the day it was last
compared. A match costs one stat. Each copy is still read in full at least once in 7 days,
on a weekday its hash picks, because that read finds and heals a damaged copy (#13012).

**It is a note, never evidence (R5).** Unreadable, another archive root, a missing copy or
one cut short: the full read runs. Orphans and refusals are never noted, so an orphan is
offered again and a refusal is reported every sweep (F6). Size is used only to notice a
copy shorter than was filed, an ordering and never identity (R1): equality is the hash's.

**The limit, named.** Damage that keeps a copy's size is found within 7 days, not the next
night. With `render_subagent_projections` on, the note is not used.
Tests: `tests/test_filed_subagents.py`.

### 2026-12-25 - the weekly rebuild settles each folder once

Record: cc-warehouse #11481. The principal, 25 Dec 2026, on the whole work list: "go ahead!".

**What happened.** The Sunday rebuild took 7 h 21 min on 20 Dec. `archive.migrate` works
through every catalog row, and with the vault retired an old version's bytes are gone, so
its row re-checked the folder from the folder's own JSONL: 7,023 rows, each reading a whole
session twice and hashing every side file. Then the chained verify hashed it all again.

**The rule.** A row whose own bytes are gone waits until every other row has run. If its
folder is settled by then (current, or written this run) it counts as unchanged; if not, it
renders the folder from its JSONL as before. No row is dropped from the count (R10).

**`--marked`.** The rebuild may take `dirty_folders`' answer, as the post-sweep build does.
Only for the configured archive, and any doubt is the full check. It is for a run `--verify`
follows: verify still hashes every file, so nothing goes unhashed that week. By hand,
`ccw archive --to` without the flag is still the full check.
Tests: `tests/test_archive_settled_once.py`.

### 2026-12-25 - an undated payload never outranks a dated one

**What happened.** The server's first full verify found 2 folders whose `prompts.jsonl` was
missing from their manifest. Claude Code now writes `sessionId` on a workflow journal's
`result` lines, so a journal is captured as a version of its session. It has no timestamp,
head selection fell back to its capture time, and that is later than the session's last
entry: the journal became the head, and the real session left the nightly build and search.
12 sessions on this archive. Nothing was lost: every transcript stayed archived.

**The rule.** In `build.head_rank_cte` and `catalog.latest_version` (R9), a row with no
`last_ts` sorts after every row that has one. Capture time orders undated rows only. This
is what R12 already asked: recency is the payload's own time. The 2026-12-17 rule (stored
rows first) still comes before it.

The cause, a journal captured as a session at all, is the next entry.
Tests: `tests/test_stored_head.py`.

### 2026-12-25 - a workflow journal is filed with its session

Record: cc-warehouse #13052.

**The rule.** Whatever `<uuid>/subagents/workflows/` holds that is not a sub-agent file
(today `<run>/journal.jsonl`) is copied to `<session folder>/workflows/<run>/`, listed in the
manifest, and a journal that grew is kept beside the first copy (the 2026-12-25 side-file
rule). The sweep no longer captures it as a session: 59 of 59 on this machine had been, in
projects named `wf_<id>`.

**Never left out unless something else keeps it (R5).** With `archive_tool_results` off, no
archive root, or a session whose transcript is packed (`.jsonl.zst`), the sidecar pass would
not file it, so it is captured as before.

**Not changed:** the `wf_` folders and rows already there. Nothing is deleted; the bytes will
sit in both places. Tests: `tests/test_workflow_journals.py`.

### 2026-12-25 - the side files of a packed session

Record: cc-warehouse #13002. Replaces the last two sentences of item 3 of "three edges of side
folders".

**The rule.** Packing takes only the transcript, so the sweep's sidecar pass visits packed
sessions too: the side folder, file-history and todos. The payload cannot be read, so the uuid
is the file's name; it only joins a session the catalog already holds, and nothing is filed for
one it does not (F4). A windowed or limited sweep leaves them for the next full one.

**The cost.** 3,683 packed sessions hold 51,160 side files on this machine. Each night their
bytes are hashed on the local disk and compared with a local note
(`packed-side-files-filed.json`, the same kind as the sub-agents' in `filed.py`). The archive is
read only when they changed, when the session's folder is gone, or once in 7 days.

**Why.** 9 changed side files, whose second copies the 2026-12-25 ruling keeps, were in sessions
packed that morning, so the sweep passed them by. Of 27,680 such files checked that day, none
was missing and 1 differed in size. Tests: `tests/test_packed_side_files.py`.

### 2026-12-26 - the daily send leaves out a file by its size and date

Record: cc-warehouse #11540, stage 2. Decided with the redesign the principal said yes to on
2026-12-26: sending compares size and date from day to day, with a full list each week.

**The exception to F1.** `send._unchanged` compares a source file's size and date with those of
the copy a receipt confirmed, or a batch still waits on, and a daily send then does not read it.
It is the third function in the fence's `SIZE_EQUALITY_SANCTIONED`. Hashing instead would read
37 GB on every send.

**What it may never decide.** A full send reads and hashes every file and does not ask it, so
bytes changed behind the same size and date are found there. The server (`intake.py`) never
asks it: a file is held only when its bytes were read and hashed there. Tests:
`tests/test_send_batch.py`, `tests/test_intake_batch.py`.

### 2026-12-26 - a smaller copy that says more takes the place

Record: cc-warehouse #11540, found by the review of the nightly compare's design.

**The fault.** "The larger copy wins" stands for "the copy that says more wins", and the two
part company in one case: claude-switcher takes the account-owner lines out of a transcript,
and the session then gains a turn shorter than what was taken out. The file is smaller and
newer, so both writers refused it, and the new turn was in no archive until the file outgrew
the old copy.

**The rule, narrowed not replaced.** A copy of the same size or smaller takes the place when
it has every line of the held one, account-owner lines aside, and at least one more
(`owner_lines.grew_after_trimming`). A copy that brings nothing new, or lacks any other line,
is refused and recorded as before. The owner lines go from the archived copy then, as they
already did whenever a trimmed session grew past the old size.

**No session was found that lost a turn.** The catalog has 12 sessions whose newest version
is smaller than an older one. None is a turn: each small copy has no dates of its own, the
shape of a workflow journal (#13052), and the one matched by size to its file is one.
Tests: `tests/test_trimmed_then_grown.py`.

### 2026-12-26 - a session is filed where it began

Record: cc-warehouse #13452. The principal, asked which project folder a session goes in when
it moved while it ran: "Q2: A", where it began. SPEC section 3's order is amended to match.

**The fault.** The hook's payload names the folder a session ended in, the sweep has only the
transcript and used the first folder in it. A session that moved could be filed under both. On
the live archive 50 of 39,278 sessions sat under two or more labels; 39 of the extra copies were
workflow journals (#13052), and 30 were older copies held whole by the larger one.

**The rule.** `capture._resolve` asks the transcript's first `cwd` first, and the payload only
when the transcript names none. Folders already in the archive stay where they are.

**Why now.** The one-server move (#11540) files from transcripts alone, so the end folder is
something the server can never know. Tests: `tests/test_capture.py`.

### 2026-12-26 - the nightly compare of two archives

Record: cc-warehouse #11540, stage 2. `src/cc_warehouse/compare.py`; nothing calls it yet.

**The rule.** Two archives of the same machine are compared file by file, by hash. A
difference passes only when one of 9 kinds explains it from evidence; everything else is
unexplained, and a night with one unexplained file is not clean. What only the server holds is
harmless only when a list the machine sent, confirmed by a receipt, names those bytes for that
session: a planted session is never "the server has more".

**Unexplained by default.** Four groups that ordinary work is expected to make have a word of
their own and still count as unexplained: side files caught at two moments, files rewritten
between the sweeps, files the Mac filed after the send, and memory in another folder of its
project. The first nights show how many there are, and only then is a kind added.

**What it remembers.** One small file of its own: the nights, which copies were behind (such a
copy must have moved by the next night), and which old files the server held, so one that goes
missing is "lost" and never "not sent". A night that did not run breaks the row. When that file
cannot be read the night is not clean, because a loss could not be told.

**Pages** are judged by what they were drawn from and with (the manifest), never read.

**Bounds.** Files are hashed a block at a time and copies are compared a line at a time from
disk. It writes to neither archive. Tests: `tests/test_compare_kinds.py`,
`tests/test_compare_night.py`.

### 2026-12-26 - `ccw send`: the way to the server, off until it is named

Record: cc-warehouse #11540, stage 2. The server's own side is `intake.py`; the gate it is
behind belongs to the machines' project.

**Off is the default.** With no `[send]` table nothing is sent, started or said. A table that
cannot be used is not "off": every try fails, and the 36-hour alert counts it.

**A yes comes only from the receipt.** rsync's exit 0 proves nothing. The receipt must name
the batch and the hash of its list, and a yes covers every batch that still waits. Anything
unread on this machine makes it a no; silence makes it "cannot tell", which is to be read as
a no.

**The capture hook is untouched.** The detached companions child starts the send last, after
the render child, so no failure of a send can reach capture. Ends that come together make one
send. None is made until one `--all` has had a yes: the first send is large, and its hour is
chosen by a person.

**`ssh_relay.py`.** A Mac's own rsync asks for `--relative`, and the server's checker knows
only `-R`. The relay changes that one word and passes every other on as it came.

**What is told.** `send-state.json` and every alert hold times and counts, never a path or a
host; an error's own text goes to `logs/capture.jsonl` only. `ccw doctor` gets one line that
never blocks, and only where `[send]` is set. Tests: `tests/test_send_*.py`.

### 2026-12-26 - the head follows the copy the archive kept

Record: cc-warehouse #11540. Found the same day as the change that caused it ("a smaller copy
that says more takes the place"), before any release held it.

**The fault.** With no vault the head was the LARGEST version of a session's folder, because the
archive kept the larger copy. Since a smaller copy can take the place when it holds every line and
more, the head could be the copy that was gone: its pages could not be built, every night.

**The rule.** Capture writes a `took-place` event for a version whose bytes are in the archive
although the ranking says otherwise. `build.head_rank_cte` puts the newest such event first, then
size as before. `last_ts` alone cannot decide: a later copy that LACKS a line is still refused.
An ordinary capture reads nothing extra: the file is hashed only when the ranking calls the new
version displaced and the archived file is not larger than it. Tests: `tests/test_stored_head.py`.

### 2026-12-26 - a rebuilt catalog keeps the project ids it can read

`ccw reindex` numbered the projects afresh, in the order of their folder names, while a
project's own settings are keyed on its id (`[project.<id>]`, section 8). One new project
folder was enough to give every later one its neighbour's settings (#1664).

The archive does not record ids, and it stays the only source of what is restored. A rebuild
now takes each project's id from the catalog it replaces, when that can be read, and gives a
project it does not know the next free number. With no old catalog, or a damaged one, every id
is new. Each new id is counted in the report, with a line saying which settings to check.

### 2026-12-28 - the server's intake has limits, and never holds a session whole

Record: cc-warehouse #11540, stage 2, point 5 of its security round.

`ccw intake` read both copies of a session into memory to compare them. For the largest
session measured (592 MB) that took 3.0 GB, the server's whole limit. It now goes through
them a line at a time (`owner_lines.LineFile`), with the same answers. One case still joined
the bytes, a file that grew after its list was made; it is copied in blocks since
`store.atomic_copy` (#13645, the same day).

**What it refuses.** A batch over 50,000 files or 5 GB, counted on the disk and on its list,
is set aside whole with an error receipt; a listed file over 5 GB is refused alone. These are
the sender's own limits, so no honest batch meets them.

**A packed file is opened only by `ccw compare`,** which gives up past 1 GB unpacked, whatever
the file says of its own size, names it, and goes on. The intake never opens one. Anything
that later opens a packed file a machine sent goes through the same limit (`cli._unzstd`).
Tests: `tests/test_intake_limits.py`.

### 2027-01-01 - `[ask]`: a machine's commands ask the server, off until it is named

Record: cc-warehouse #11540, stage 3. The login and the gate the question goes through belong
to the machines' project.

**Off is the default.** With no `[ask]` table every command works on this machine's own data,
as before. A table that cannot be used stops the command: an answer from here would look right
and be old. It is never a silent way back.

**One word on the command line, `ask`.** The question is JSON on stdin, so no shell ever reads
a word that was typed. The server runs `ccw answer`, which takes no argument and allows only
what `menu.py` lists. Both machines check a question with the same function (`menu.read`), so
what would be refused does not leave. A value that starts with `-` is refused: it could pose
as another option, `--update` among them.

**What crosses.** `status` and `health` as text; `search` as rows, at most 200, with secrets
masked before each snippet is cut; `find`, which says which sessions these are and where they
lie, and nothing they hold. An answer is at most 1.5 MB as it travels. Rows that do not fit
are left out from the end and counted; text that does not fit is refused whole.

**A share and a page are made on the machine that asks,** from a read-only view of the
server's archive (`[ask].view`), so redaction knows the identity it has to hide and no
conversation crosses that login. The bytes count only when they hash to what the server
named, and only for a session that was asked for. `ccw render --session` without `--open`
never asks: it is the capture hook's own child.

**Search has two halves.** The server answers for its own archive; this machine's index
answers for the other `[search.roots]`. `[ask].machine` says which root is the server's, and
is required when there are roots, since a wrong guess loses a machine or shows it twice. A
half that cannot answer is named, and the exit code is then 3. The ranks come from two
indexes, so across the two the order is close and not exact. The old rows of the server's
machine stay in this index, unshown, for the way back.

**When it goes wrong** there is one plain line and no part of an answer. 2 is wrong use, 3 is
no answer. The detail goes to this machine's `logs/capture.jsonl` as `ask-failed`, without the
words of the question. The server logs nothing, and says no error's own text, which may repeat
the question.

**The server's login cannot see the session folders,** so `health` looks at none (the next
entry says what it judges).
Neither database uses SQLite's WAL mode, so a login that cannot write can read both. Tests:
`tests/test_ask_*.py`, where the login is shut out of every write.

**Search reads the index a fixed number of times.** It ran the whole search again for each
result shown. Tests: `tests/test_search_shown.py`.

### 2027-01-01 - `send_only`: a machine that only sends, off until the config says so

Record: cc-warehouse #11540, stage 3. One server keeps the archive, so this machine must stop
writing its own, and everything that judged the machine by that archive has to judge it by the
server's word.

**One setting, top level: `send_only = true`.** Absent or false, every command, line and exit
code is as it was. `archive_root`, the catalogue and the search index stay where they are,
unused, so the way back is to take one line out.

**It needs a `[send]` table that can be used.** Without one a session would be neither archived
nor sent, so the setting is refused: the machine archives as before, and doctor FAILs, saying
both. A wrong or missing `[ask]` does not refuse it, because months after the switch one typo
would start a second writer on an old archive. The sends go on, doctor FAILs, and only the
commands that ask stop.

**One guard, before any verb runs** (`cli._refused_here`), from one table of the verbs that
write the archive or the catalogue. It reads the machine's own config, so no `--config` gets
round it. `sweep`, `repair` and `archive` are started by timers, so they end with one line and
exit 0; the others say the same as an error, exit 2. `relocate` and `project rename`, `move` and
`merge` say to run it on the server. Reading, and every `--dry-run`, still works. A new verb
fails a test until it is put on one side.

**A session's end starts a send and nothing else.** The hook still never raises and never
waits. A session outside the homes that are sent is an error, since no send would ever find it.
A session's end sends even when this machine has lost its own record of a first full send:
elsewhere that gate saves a large first send for a chosen hour, here nothing else keeps the
session.

**What doctor says is the machine's own side, and no network is used.** `send` decides. It FAILs
when a file is not held, when there was no yes for 36 hours although sends were tried, and when
sessions went on but nothing was tried. A machine that was off gets those 36 hours from its
return, once. `uncaptured` counts the sessions whose present version has no yes, with the age of
the oldest, and never FAILs: it is above zero whenever a session is open. `overdue` FAILs for a
session that was there when the last yes was listed and that the server has in no version, such
as one behind a link. The lines about sweeps, renders and folders are left out.

**`ccw health` is the server's side.** A server has no capture hook, so doctor's lines were the
wrong ones there. It judges the archive's marker and the last finished sweep, 36 hours at most.

**`ccw holds` reads the view** (`[ask].view`), never the old archive, which would say no to all
that is new. With no view it answers nothing, exit 2, so nothing is packed.

**`heartbeat.json` is kept alive by a yes,** because other tools read it to see that the archive
is written. It is written only when the last one is 12 hours old: a job that sends when this
file changes would otherwise start itself for ever. The time a sweep last wrote the share stays
beside it (`share_swept_at`), so after the way back no send counts as a write to the share.

**The way back:** take `send_only` and `[ask]` out, then `ccw sweep`. It files everything made
meanwhile, once. One thing it cannot read is a session packed (`.jsonl.zst`) since the switch:
only the server has that one's words, so packing waits until the way back is no longer wanted.

**Left open:** a rename from this machine. A rename anywhere moves no folder: new versions go
under the new label, and the old folder stays as it was. Tests: `tests/test_send_only.py`,
`tests/test_send_only_doctor.py`, `tests/test_health.py`.


### 2027-01-02 - the nightly compare: 2 kinds for files written over in the night

Record: cc-warehouse #11540, stage 2. The first real night had 5 unexplained files, all in the
group "files rewritten between the sweeps", in 3 sessions that worked between 2 and 5 AM. So
2 kinds were added, as the entry of 2026-12-26 says it is done: 11 in all.

**"rewritten files, the Mac has the older".** A title, a sub-agent's `meta.json` or
`precompact.json` that differs. A confirmed list must name the server's bytes for that file in a
batch since the Mac's sweep began, and none may name the Mac's in that batch or later.

**"older compaction drafts only the Mac has".** Claude Code keeps one `precompact.json` and
removes it once used, so the sender may never see the one the Mac's sweep kept. It passes only
when it is this session's own, the Mac's transcript is the start of the server's, and the server
holds what came after it: a later draft that was sent, or the session's own compaction, later by
the clock and below the line the draft was made at. Measured on 83 real drafts of 8 days: 21
were gone from the source and all 21 pass; 62 were still there and none does.

A draft the server held on an earlier night and lacks now is "lost", as with file history.
Agreed with Network_Plan-main (67ab7d8b), which asked for the 2 tests on the transcript.
