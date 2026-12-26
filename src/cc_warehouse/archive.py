"""Archive-first layout: one self-contained folder per session (ticket 19).

DESIGN 15 entry 2026-08-02. The product is a READABLE ARCHIVE: the projected
folder tree is the deliverable, it gets backed up, it outlives `~/.claude`, and
different consumers take the markdown, the HTML or the raw JSONL from it.

    <root>/<label>/<YYYYMMDD-HHMMSS><offset>_<uuid>/
        <uuid>.jsonl                 the source, a REAL file
        transcript.md  transcript.compact.md
        conversation.html  conversation.compact.html
        manifest.json

THE LOAD-BEARING RULE, R4 as amended 2026-08-02: once the source JSONL lives
INSIDE an archive folder, that file is store-class data sitting in the one tree
the rebuild module is allowed to delete from. This module therefore has NO
deletion primitive at all, and the fence in tests/test_fences.py enforces that
by AST. Generated files are overwritten in place by atomic_write; the JSONL is
written once and never rewritten, and no folder containing one is ever removed.
Without that rule, maintenance code can destroy the only copy.

Migration reads from `objects/`, never from `~/.claude/projects`: four stored
objects have no surviving source, and reversing the order loses them
permanently.
"""

import errno
import hashlib
import json
import re
import sqlite3
import time
from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

from cc_warehouse import build, catalog, external, parser, render, render_version, sidecars, store
from cc_warehouse.config import Config, layout_problem
from cc_warehouse.owner_lines import grew_after_trimming
from cc_warehouse.parser import parse_session, parse_session_blocks
from cc_warehouse.reports import BatchReport, ItemOutcome

_JSONL_SUFFIX = ".jsonl"
_MANIFEST = "manifest.json"

# The O_EXCL lock this operation runs under (R14). Public so the CLI and the
# oracle tests name the same lock rather than two spellings of it.
ARCHIVE_LOCK = "archive"

# Ruling (a), 2026-08-02: a file is a SESSION if any entry carries a sessionId.
# Emptiness is a SEPARATE question, already answered by the hidden flag: a
# session with no conversation is ARCHIVED (its JSONL is kept) but gets no
# markdown or HTML. Measured before adoption: the single "skip anything with no
# conversation" rule would also have discarded 139 real UUID-named sessions.
GENERATED_NAMES = (
    "transcript.md",
    "transcript.compact.md",
    "conversation.html",
    "conversation.compact.html",
    _MANIFEST,
)


@dataclass(frozen=True)
class FolderResult:
    """What one session's folder write did. `wrote_projections` is False for a
    conversation-free session, which is archived without markdown or HTML.
    `skipped_current` (ticket 30) is True when `wrote_projections` is True but
    this call left the five files untouched because they already matched."""

    directory: Path
    jsonl: Path
    wrote_projections: bool
    replaced: bool = False
    refused_smaller: bool = False
    # Ticket 30's flagged equal-size case, mechanism 2's twin: the offered
    # payload was the same SIZE as the archived one but not the same BYTES.
    # A distinct field from `refused_smaller` on purpose - the reason is
    # different, and folding it into that field would misreport it in the
    # manifest and in `MigrationReport.summary()`.
    refused_equal_size: bool = False
    skipped_current: bool = False


@dataclass
class MigrationReport:
    """R10: a batch reports every failed item BY NAME and carries on.

    That rule is why the first build at scale was diagnosable at all: it named
    the nine failures and finished the other 13,599 instead of aborting on the
    first.
    """

    written: int = 0
    archived_without_projections: int = 0
    # Ticket 30: a folder whose five files already matched this run's payload,
    # config and renderer, so nothing was read, rendered or written for it.
    # Counted separately from `written` (never inside it): `written` says how
    # much WORK this run did, and folding a no-op into it would make a fast,
    # correct run misreport as having redone everything (F6).
    skipped_current: int = 0
    # R14: a live holder makes the run refuse rather than interleave. Reported
    # as its own field so the CLI can exit non-zero on a refusal WITHOUT
    # counting a no-op that wrote nothing as a success.
    lock_held: bool = False
    skipped_not_a_session: list[str] = field(default_factory=list[str])
    refused_smaller: list[str] = field(default_factory=list[str])
    # Ticket 30's flagged equal-size case: same size as archived, different
    # content. Counted separately from `refused_smaller` (never folded in)
    # because F6 says the reason is never allowed to go silent.
    refused_equal_size: list[str] = field(default_factory=list[str])
    failed: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    # W-20260929-A82: folders skipped because their manifest is unreadable. Held
    # for `ccw repair`, never counted as failed, so the weekly job stays green.
    held: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])

    def summary(self) -> str:
        if self.lock_held:
            return "refused: the archive lock is held by a live holder"
        return (
            f"{self.written} folders written"
            f" ({self.archived_without_projections} archived without projections),"
            f" {self.skipped_current} unchanged,"
            f" {len(self.skipped_not_a_session)} not sessions,"
            f" {len(self.refused_smaller)} refused as smaller,"
            f" {len(self.refused_equal_size)} refused as equal-size mismatch,"
            f" {len(self.failed)} failed"
            + (f", {len(self.held)} held for repair" if self.held else "")
        )


_CONVERSATION_ROLES = ("user", "assistant")


def agent_id_of(data: bytes) -> str | None:
    """The `agentId` of a sub-agent transcript, or None if this is not one.

    THE DISCRIMINATOR, and it is measured rather than assumed. "Any entry has an
    agentId" is WRONG twice over: a main session's `started` / `result` entries
    carry one (173 of each in the corpus), and a main session that embeds
    sidechain entries carries one on those. Both would be misread as sub-agent
    transcripts, and the second was caught by a fixture rather than by reasoning.

    What separates them cleanly, sampled 2026-08-03 over 200 sub-agent files and
    1,500 main sessions: in a sub-agent transcript EVERY conversational entry
    carries the agentId (10,182 of 10,182, 100%); in a main session NONE do
    (0 of 34,732). A session that merely embeds a sidechain has some but not
    all, so requiring ALL of them keeps it a session.

    Identity from CONTENT, never from the filename. `agent-` is a path
    convention of `~/.claude`, and F4 exists because the specimen derived
    identity from paths and it cost it correctness.
    """
    found: str | None = None
    seen = 0
    for entry in parser.each_entry(data):
        if entry.get("type") not in _CONVERSATION_ROLES:
            continue
        seen += 1
        value = entry.get("agentId")
        if not isinstance(value, str) or not value:
            return None  # one conversational entry without it is enough
        found = found or value
    return found if seen else None


def parent_uuid_of(data: bytes) -> str | None:
    """The session a sub-agent belongs to: its `sessionId`, which is the
    PARENT'S uuid rather than its own (measured across all 1,420 real files)."""
    return parse_session(data).session_uuid


def is_subagent(data: bytes) -> bool:
    """True when this payload is a sub-agent transcript rather than a session."""
    return agent_id_of(data) is not None


def is_session(data: bytes) -> bool:
    """True when any entry carries a `sessionId` AND no `agentId`.

    Ruling (a), 2026-08-02, said a file is a session if any entry carries a
    sessionId. NARROWED 2026-08-03 (ticket 21) after measuring what sub-agent
    transcripts actually contain: all 1,420 carry a sessionId, and the value is
    THE PARENT'S. So the rule as written says yes to every sub-agent file, and
    acting on it would compute the parent's folder, name the payload
    `<parent-uuid>.jsonl`, and let the replace-if-larger rule OVERWRITE the
    parent's transcript - the common case, not the edge one, since a sub-agent
    has a median 192 KB against a session's 3.7 KB.

    The rule was right about what it was written for and blind to a case absent
    from the corpus it was measured on. It is narrowed, not replaced: the
    7 workflow journals it was written to exclude are still excluded.
    """
    return parse_session(data).session_uuid is not None and not is_subagent(data)


# Where a sub-agent goes when its parent session is not in the archive. Measured
# 2026-08-03: ZERO of the 1,420 real sub-agents are orphaned against the
# warehouse, so this is a net for a case that does not exist yet - which is
# exactly when it is cheap to build and expensive to retrofit.
ORPHAN_LABEL = "_orphaned-subagents"
# Sourced from `sidecars`, not spelled again here (R9). That module owns the list
# of what may sit beside a transcript, and a second spelling of any of these
# names is a second chance for the two to drift.
SUBAGENTS_DIR = sidecars.SUBAGENTS_DIR
TOOL_RESULTS_DIR = sidecars.TOOL_RESULTS_DIR
WORKFLOWS_DIR = sidecars.WORKFLOWS_DIR
CUSTOM_TITLE_FILE = sidecars.CUSTOM_TITLE_FILE
CLASSIFIER_ERROR_FILE = sidecars.CLASSIFIER_ERROR_FILE
PRECOMPACT_FILE = sidecars.PRECOMPACT_FILE
MODEL_CALLS_DIR = sidecars.MODEL_CALLS_DIR
# Every version of `precompact.json` this archive has seen, content-addressed
# (`<sha12>.json`, the `_memory-history` pattern). Not in GENERATED_NAMES (R4).
PRECOMPACT_HISTORY_DIR = "precompact-history"
_PRECOMPACT_VERSION_HEX = 12
_VERSION_HEX = 12
_META = "meta.json"

# The per-session anomaly record (ticket 38), and it is a NOTICE FILE rather
# than a manifest key on purpose. The manifest is re-rendered minutes later by
# `build` or the detached render child, neither of which can see the source
# directory, so a manifest key would freeze at whatever the copier last saw.
# About 617 hidden sessions have no manifest at all (28,787 JSONL against 28,170
# manifests), and a hidden session is exactly the kind most likely to be
# forgotten. Deliberately NOT in GENERATED_NAMES: it is not regenerable from the
# payload, not required for a folder to be complete, and not the rebuild
# module's to delete (R4).
SIDECAR_NOTICE = "sidecars.json"

# Where a sidecar dir whose transcript is nowhere goes (ruling (d)), under
# NOT_SESSIONS_LABEL, which build.RESERVED_LABELS already keeps out of
# walk_folders.
STRANDED_DIR = "stranded-sidecars"
_STRANDED_NOTE = "stranded.json"

FILE_HISTORY_DIR = external.FILE_HISTORY_DIR
TODOS_DIR = external.TODOS_DIR

# Where file-history snapshots go when no archived session holds their id (39b).
STRANDED_FILE_HISTORY_DIR = "stranded-file-history"

# This session's referenced paste-cache files (39e). Unlike FILE_HISTORY_DIR and
# TODOS_DIR, its source (`~/.claude/paste-cache/<hash>.txt`) is reached only by
# joining through `history.jsonl` - see `paste_hashes_by_session` - never by a
# per-session directory, so it has no home in `external.py`'s SESSION_STORES.
PASTES_DIR = "pastes"

# Manifest key per COMPANION DIRECTORY, and the noun `verify_folder` uses for it.
# All are top-level manifest keys per DESIGN 6, never a `loss` amendment: a copied
# file is not a lost one, the same distinction ticket 18's `unrecognised` key had
# to make.
#
# ONE MAP FOR FIVE NAMES, and that is the point rather than tidiness. Ticket 38
# built this for two names it owns; ticket 39 adds three whose SOURCE lives
# somewhere completely different (a sibling of `projects/` rather than a child of
# the session directory). What they have in common is everything that happens
# after the bytes are found: mirrored under the session folder, recorded with
# name/sha256/bytes, hash-verified, never deleted by the rebuilder. A second map
# would have drifted from this one the first time either was touched, which is
# C12's whole argument.
COMPANION_MANIFEST_KEYS = {
    TOOL_RESULTS_DIR: "tool_results",
    WORKFLOWS_DIR: "workflows",
    FILE_HISTORY_DIR: "file_history",
    TODOS_DIR: "todos",
    PASTES_DIR: "pastes",
}
_COMPANION_NOUNS = {
    TOOL_RESULTS_DIR: "tool-result",
    WORKFLOWS_DIR: "workflow file",
    FILE_HISTORY_DIR: "file-history entry",
    TODOS_DIR: "todo file",
    PASTES_DIR: "paste",
}

# THE FENCE the operator asked for, in data form: every name `sidecars` says may
# sit beside a transcript maps to the function that copies it, and the oracle
# suite asserts both that the key set matches exactly and that every named
# function exists. A name acknowledged without a copier is the F6 shape (parses,
# is tested, does nothing); a copier for a name nobody listed is a sibling that
# never gets flagged when it changes shape.
COPIERS = {
    SUBAGENTS_DIR: "write_subagent",
    TOOL_RESULTS_DIR: "copy_companion_dir",
    WORKFLOWS_DIR: "copy_companion_dir",
    CUSTOM_TITLE_FILE: "write_custom_title",
    CLASSIFIER_ERROR_FILE: "write_session_file",
    PRECOMPACT_FILE: "write_precompact",
}

# The same fence one level down (2026-12-09, record #10228): every non-`agent-`
# name `sidecars.SUBAGENT_CHILD_PATTERN` accepts under `subagents/` maps to what
# copies it. `workflows/` holds Workflow-tool sub-agents, carried by the
# sub-agent writer; `model-calls/` is NOT a sub-agent and has its own copier.
SUBAGENT_CHILD_COPIERS = {
    WORKFLOWS_DIR: "write_subagent",
    MODEL_CALLS_DIR: "copy_model_calls",
}

# Where a payload that is NOT a session lives (ticket 25.6). Reserved in
# build.RESERVED_LABELS, so walk_folders never yields its children as session
# folders; an unreserved name here would make `ccw archive --verify` report
# every file under it as a malformed session.
NOT_SESSIONS_LABEL = "_not-sessions"

# Non-sessions that arrived through `ccw import`, kept apart from the workflow
# journals so the tree says where each came from.
IMPORTED_DIR = "imported"
_ORPHAN_NOTE = "orphan.json"

# Where whole-file snapshots of `~/.claude/history.jsonl` live (ticket 39c).
# Unlike every other store this module archives, `history.jsonl` is not keyed
# by session id at all: it is one file shared by every session on the machine,
# so there is no session folder to nest a copy under. It lands here instead,
# content-addressed by its own bytes.
HISTORY_SNAPSHOTS_DIR = "history-jsonl-snapshots"


@dataclass(frozen=True)
class SubagentResult:
    directory: Path
    jsonl: Path
    orphaned: bool = False
    replaced: bool = False
    refused_smaller: bool = False
    # write_session_folder's ticket-30 twin: same size as archived is not the
    # same thing as same bytes (F1). See write_subagent's docstring.
    refused_equal_size: bool = False
    # Ticket 37: True when ANY file was written this call (first JSONL write, a
    # replace, meta.json, the orphan note). `replaced` alone cannot tell "first
    # ever write" from "nothing to do", and meta.json used to be rewritten on
    # every call: one daily sweep rewrote 2,501 of 2,505 of them (2026-09-06),
    # so every sub-agent folder's mtime said "today" whatever day it arrived.
    wrote: bool = False

    @property
    def refused(self) -> bool:
        return self.refused_smaller or self.refused_equal_size

    @property
    def unchanged(self) -> bool:
        """Nothing was written AND nothing was refused: the call was a no-op.

        A refusal is NOT unchanged; it is the F6 signal the caller must still
        surface, and sub-agents have no manifest to record it in."""
        return not (self.wrote or self.refused)


def write_subagent(
    archive_root: Path,
    label: str,
    data: bytes,
    timezone: str,
    *,
    meta: bytes | None = None,
    companions: Sequence[tuple[str, bytes]] = (),
    render_options: render.RenderOptions | None = None,
) -> SubagentResult:
    """Write one sub-agent transcript inside the session that spawned it.

        <label>/<stamp>_<parent-uuid>/subagents/<stamp>_<agentId>/
            <agentId>.jsonl
            meta.json

    A FOLDER per sub-agent rather than a loose file, and the reason is the
    principal's stated future: markdown and HTML for sub-agents. Loose files make
    that day a restructure of every session folder in a 13,829-folder archive;
    folders make it purely additive. The container costs nothing now.

    NO markdown or HTML is generated by default: sub-agents are archived, not
    rendered, unless `render_options` is given (ticket 28.11, the flag this
    docstring used to record as future work). When given, the same four files a
    session gets -- transcript.md, transcript.compact.md, conversation.html,
    conversation.compact.html -- are written beside this sub-agent's own JSONL,
    via `store.write_if_changed` (idempotent, so a re-run with unchanged content
    writes nothing) rather than the session writer's whole incremental-skip and
    manifest machinery, which a sub-agent has no manifest to drive anyway.

    `meta.json` is Claude Code's companion file and it travels with the payload,
    because it is the only record of what the agent WAS (`agentType`,
    `description`). Losing it leaves folders nobody can tell apart.

    When the parent's folder does not exist the transcript is NOT dropped and NOT
    silently attached to something else: it goes to
    `_orphaned-subagents/<label>/` with a note naming the parent it is waiting for.

    Same replace-if-larger rule as write_session_folder (R1 as amended): a larger
    payload replaces, a smaller one is refused, and EQUAL size is never assumed to
    mean equal content (F1) - found live, closed 2026-08-23, the same defect
    ticket 30 had already fixed in write_session_folder but not here. There is no
    manifest.json for a sub-agent to record a refusal in; `SubagentResult.
    refused_equal_size` is what F6 has to lean on here instead.
    """
    agent_id = agent_id_of(data)
    if agent_id is None:
        raise ValueError("payload is not a sub-agent transcript; use write_session_folder")

    meta_parsed = parse_session(data)
    parent = _parent_folder(archive_root, label, meta_parsed.session_uuid, timezone)
    orphaned = parent is None
    if parent is None:
        directory = (
            archive_root
            / build.component(ORPHAN_LABEL)
            / build.component(label)
            / build.subagent_folder_name(meta_parsed.first_ts, agent_id, timezone)
        )
    else:
        directory = parent / SUBAGENTS_DIR / build.subagent_folder_name(
            meta_parsed.first_ts, agent_id, timezone
        )
    make_folder(archive_root, directory)

    jsonl = directory / f"{agent_id}{_JSONL_SUFFIX}"
    replaced = refused_smaller = refused_equal_size = wrote = False
    if not jsonl.exists():
        store.atomic_write(jsonl, data, check=True)
        wrote = True
    else:
        # R1 as amended: size answers "which of two payloads KNOWN to differ is
        # larger", never "are these the same bytes".
        existing_bytes = jsonl.read_bytes()
        if len(data) > len(existing_bytes):
            store.atomic_write(jsonl, data, check=True)
            replaced = True
        elif len(data) < len(existing_bytes):
            refused_smaller = True
        elif store.only_zeroed(existing_bytes, data):
            _heal(jsonl, data)
            replaced = True
        elif data != existing_bytes:
            # F1: equal size is not equal content. Same conservative branch as
            # smaller (R5) - see the docstring above.
            refused_equal_size = True

    # Ticket 37: meta.json and the orphan note are compared before they are
    # written, like the JSONL above. Both used to be rewritten on every call.
    if meta is not None:
        wrote |= store.write_if_changed(directory / _META, meta, check=True)
    # Ticket 38: `agent-<id>.forked-skill.json` and its `.marker.json` sibling,
    # 10 of each in the live tree and copied by nothing until now. Same argument
    # as meta.json - they are the only record of what the agent was set up to be,
    # so they travel with the payload rather than being left behind.
    for name, payload in companions:
        wrote |= store.write_if_changed(directory / Path(name).name, payload, check=True)

    # Ticket 28.11. THE PAYLOAD THAT RENDERS IS THE ONE THAT SURVIVED (ticket 29's
    # lesson, applied here too): on a refusal this reads the JSONL back off disk
    # rather than rendering the declined `data`, so the markdown/HTML never
    # describe a payload that lost the replace-if-larger check above.
    # `write_if_changed` makes every one of the four writes idempotent, so this
    # runs unconditionally rather than needing its own skip-if-current check the
    # way `write_session_folder` needs one for its five files.
    if render_options is not None:
        rendered = jsonl.read_bytes() if (refused_smaller or refused_equal_size) else data
        full_md, compact_md = render.render_markdown(rendered, render_options)
        full_html, compact_html = render.render_html(rendered, render_options)
        md_name, compact_md_name, html_name, compact_html_name, _manifest_name = GENERATED_NAMES
        wrote |= store.write_if_changed(directory / md_name, full_md)
        wrote |= store.write_if_changed(directory / compact_md_name, compact_md)
        wrote |= store.write_if_changed(directory / html_name, full_html)
        wrote |= store.write_if_changed(directory / compact_html_name, compact_html)

    if orphaned:
        note = {
            "parent_session_uuid": meta_parsed.session_uuid,
            "agent_id": agent_id,
            "reason": "the parent session was not in the archive when this was written",
        }
        wrote |= store.write_if_changed(
            directory / _ORPHAN_NOTE,
            json.dumps(note, sort_keys=True, indent=2).encode("utf-8") + b"\n",
        )
    if parent is not None and (wrote or replaced):
        mark_dirty(parent)
    return SubagentResult(
        directory, jsonl, orphaned, replaced,
        refused_smaller=refused_smaller, refused_equal_size=refused_equal_size,
        wrote=wrote or replaced,
    )


def _parent_folder(
    archive_root: Path, label: str, parent_uuid: str | None, timezone: str
) -> Path | None:
    """The parent session's folder, or None when it is not in the archive.

    Found by SCANNING for the uuid suffix rather than computing the name,
    because the folder name encodes the parent's own start time and a sub-agent
    does not know it. Scoped to the one project directory, so this is a listing
    rather than a walk.
    """
    if not parent_uuid:
        return None
    project = archive_root / (build.component(label) or "_unlabeled")
    if not project.is_dir():
        return None
    suffix = f"_{parent_uuid}"
    for child in project.iterdir():
        # Name first: `is_dir` is a network round trip on a share, and asking it of
        # every sibling cost one per session in the project, per sub-agent (#8759).
        if child.name.endswith(suffix) and child.is_dir():
            return child
    return None


def session_folder(
    archive_root: Path, label: str, session_uuid: str | None, timezone: str
) -> Path | None:
    """Public alias of the session-folder locator (ticket 38).

    `capture` and `sweep` both need the SAME answer to "where does this session's
    folder live" that `write_subagent` uses to nest a sub-agent, and a second
    implementation would be the F8 class: two ways to compute one truth, drifting
    apart the first time either is touched. Same shape and same argument as
    `sole_jsonl` above.
    """
    return _parent_folder(archive_root, label, session_uuid, timezone)


def subagent_records(session_dir: Path) -> list[dict[str, object]]:
    """This session's sub-agents, as the manifest records them (ticket 21e).

    Without this a deleted sub-agent folder is UNDETECTABLE: verify would see
    five valid files, a matching source hash and a correct folder name, and
    report clean. That is the most dangerous kind of green.
    """
    out: list[dict[str, object]] = []
    for agent_id, jsonl in _subagent_files(session_dir):
        payload = jsonl.read_bytes()
        out.append({
            "agent_id": agent_id,
            "sha256": store.sha256_hex(payload),
            "bytes": len(payload),
        })
    return out


def _subagent_files(session_dir: Path) -> list[tuple[str, Path]]:
    """(agent_id, path) for every sub-agent JSONL in this folder: the ONE listing
    both `subagent_records` (what a manifest records) and `_subagent_problems`
    (what verify compares against it) read, so the two cannot disagree (R9)."""
    subs = session_dir / SUBAGENTS_DIR
    if not subs.is_dir():
        return []
    return [
        (jsonl.stem, jsonl)
        for folder in sorted(p for p in subs.iterdir() if p.is_dir())
        for jsonl in sorted(folder.glob(f"*{_JSONL_SUFFIX}"))
    ]


@dataclass(frozen=True)
class SidecarCopy:
    """What one mirror pass did. `refused` and `errors` carry relative POSIX
    paths so a report or a log line can name the exact file (R10/F6); a count
    alone cannot be checked against the tree afterwards."""

    written: int = 0
    unchanged: int = 0
    refused: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()

    @property
    def touched(self) -> int:
        return self.written + self.unchanged


def write_companion_file(
    session_dir: Path, name: str, relative: Path, data: bytes
) -> str:
    """Place one copied file under `<session>/<name>/<relative>`.

    The file-level half of the pair. `todos/` needs it because that store holds
    loose FILES keyed by a name prefix rather than a directory per session, so
    there is no source directory to mirror.

    THE LAYOUT IS A MIRROR, not a rename, and two things force it. The JSONL's
    own `persistedOutputPath` resolves by basename, so a renamed copy stops
    answering the question a reader actually has; and the obvious alternative,
    a `<stamp>_` prefix like sub-agent folders get, would have to come from the
    file's mtime, which R12 forbids as a source of displayed time.

    Never overwrites (R5): bytes that differ from the file already there are kept
    beside it as a version (`_write_version`). The caller records the rare
    refusal; this returns it.
    """
    outcome = _write_one(session_dir / name, relative, data)
    if outcome == "wrote":
        mark_dirty(session_dir)
    return outcome


def _write_one(destination_dir: Path, relative: Path, data: bytes) -> str:
    """The single-file half of every sidecar write, guard included.

    The guard is not theatre: `relative` reaches here from a directory walk of a
    tree this project does not own, and a path that climbs out of the session
    folder would write source-class data somewhere nobody would look for it
    (F9). It refuses rather than normalising, because a caller that produced
    such a path has a bug worth seeing.
    """
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"a sidecar path may not escape its session folder: {relative}")
    target = destination_dir / relative
    # Anchored at the session folder (or the stranded folder), which must
    # exist already; `destination_dir` itself (tool-results/, todos/) may not.
    make_below(destination_dir.parent, target.parent)
    outcome = store.write_if_absent(target, data)
    return _write_version(target, data) if outcome == "refused" else outcome


def _write_version(target: Path, data: bytes) -> str:
    """Keep bytes whose name is taken by DIFFERENT bytes, beside the first copy,
    as `<stem>.<sha12><suffix>` (DESIGN 15, 2026-12-25). Nothing is overwritten
    (R5) and a second pass finds the version already there. "refused" is left
    for a version name that itself holds other bytes."""
    digest = store.sha256_hex(data)[:_VERSION_HEX]
    version = target.with_name(f"{target.stem}.{digest}{target.suffix}")
    return store.write_if_absent(version, data)


def _mirror_tree(
    destination: Path, source_dir: Path, *, wanted: Callable[[str], bool] | None = None
) -> SidecarCopy:
    """Copy every file under `source_dir` to the same relative path under
    `destination`, skipping ignored names at any depth.

    RECURSES, and the real corpus is why: `pdf-<uuid>/page-NN.jpg` (72 files in
    19 dirs) is referenced by no JSONL at all, so a top-level listing would both
    flatten the structure and drop the only record of it.

    Per-file failures are collected and the pass continues (R10). One unreadable
    file must never cost a capture the other 2,083. `wanted` leaves out files
    another copier carries, by file name.
    """
    try:
        candidates = sorted(source_dir.rglob("*"))
    except OSError as exc:
        return SidecarCopy(errors=(f"{source_dir.name}: {type(exc).__name__}: {exc}",))

    written = unchanged = 0
    refused: list[str] = []
    errors: list[str] = []
    for source in candidates:
        relative = source.relative_to(source_dir)
        if any(part in sidecars.IGNORED for part in relative.parts):
            continue
        try:
            if (wanted is not None and not wanted(source.name)) or not source.is_file():
                continue
            outcome = _write_one(destination, relative, source.read_bytes())
        except (OSError, ValueError) as exc:  # noqa: PERF203 - R10: name it and carry on
            errors.append(f"{relative.as_posix()}: {type(exc).__name__}: {exc}")
            continue
        if outcome == "wrote":
            written += 1
        elif outcome == "unchanged":
            unchanged += 1
        else:
            refused.append(relative.as_posix())
    return SidecarCopy(written, unchanged, tuple(refused), tuple(errors))


def copy_companion_dir(session_dir: Path, name: str, source_dir: Path) -> SidecarCopy:
    """Mirror one whole companion directory into its session's archive folder.

    The generic copier ticket 38 is built around, widened by 39b to the stores
    that live outside the session directory. It matches no file names at all, so a
    new shape inside any of them is archived rather than lost. New name shapes
    appear often (`toolu_<id>.txt` gave way to `[a-z0-9]{9}.txt`, then
    `mcp-<server>-<tool>-<ts>.txt`), which is exactly why matching names here would
    have been the wrong instinct.

    WIDENED RATHER THAN COPIED. `file-history/` is a flat directory of versioned
    snapshots, which is mechanically what `tool-results/` already was, so 39b adds
    two NAMES rather than a second mirroring mechanism. A `copy_external_dir` twin
    would have drifted from this the first time either was touched.
    """
    if name not in COMPANION_MANIFEST_KEYS:
        raise ValueError(f"not a known companion directory: {name!r}")
    copied = _mirror_tree(session_dir / name, source_dir)
    if copied.written:
        mark_dirty(session_dir)  # once per directory, not once per file
    return copied


def companion_records(session_dir: Path, name: str) -> list[dict[str, object]]:
    """This session's copied sidecar files, as the manifest records them.

    The twin of `subagent_records` and it exists for the same reason: without
    it, a deleted tool result is UNDETECTABLE. Verify would see five valid
    generated files, a matching source hash and a correct folder name, and
    report clean. `name` is the path RELATIVE to the sidecar dir, in POSIX form,
    so the nesting survives the record too.
    """
    out: list[dict[str, object]] = []
    for relative, path in _companion_files(session_dir, name):
        payload = path.read_bytes()
        out.append({
            "name": relative,
            "sha256": store.sha256_hex(payload),
            "bytes": len(payload),
        })
    return sorted(out, key=lambda record: str(record["name"]))


def _companion_files(session_dir: Path, name: str) -> list[tuple[str, Path]]:
    """(POSIX relative name, path) for every file under one companion directory:
    the ONE listing `companion_records` and `_companion_problems` both read (R9).

    A temp-shaped name (`store.is_temp_name`, a copy still in flight or one a
    killed process left) is never listed, so no manifest ever records one
    (W-20260929-A82; `stray_temp_files` reports them instead)."""
    root = session_dir / name
    if not root.is_dir():
        return []
    out: list[tuple[str, Path]] = []
    for path in root.rglob("*"):
        relative = path.relative_to(root)
        if any(part in sidecars.IGNORED for part in relative.parts) or not path.is_file():
            continue
        if store.is_temp_name(path.name):
            continue
        out.append((relative.as_posix(), path))
    return out


def stray_temp_files(session_dir: Path) -> list[Path]:
    """Every temp-shaped file anywhere in a session folder (W-20260929-A82): a
    write in flight, or the debris of a killed one. Reported by `ccw repair`,
    never recorded in a manifest and never deleted (R4)."""
    if not session_dir.is_dir():
        return []
    return sorted(p for p in session_dir.rglob("*") if store.is_temp_name(p.name) and p.is_file())


def _appended(data: bytes, record: dict[str, object]) -> bool:
    """A sub-agent GREW the way a live resume grows it: the new bytes are the
    recorded bytes plus more (W-20260929-A76, A82; ruling: Gavin, 2026-09-29).
    R1: the sha256 of the first <recorded bytes> bytes must equal the record's
    sha256, so the hash decides; size only picks which bytes to hash and says
    the file is longer. A larger file that is not an append is a change ccw did
    not make (tests/test_a82_held_growth_displaced.py)."""
    return _grew(record, len(data), lambda size: store.sha256_hex(data[:size]))


def _appended_file(path: Path, record: dict[str, object]) -> bool:
    """`_appended` for a file on disk, hashed in pieces (#12213)."""
    return _grew(record, path.stat().st_size, lambda size: store.sha256_file(path, size))


def _grew(record: dict[str, object], length: int, prefix_sha: Callable[[int], str]) -> bool:
    size = record.get("bytes")
    sha = record.get("sha256")
    if not isinstance(size, int) or isinstance(size, bool) or not isinstance(sha, str):
        return False
    # R1 as amended: an ordering ("is it longer"), never equality by size.
    if length <= size:
        return False
    return prefix_sha(size) == sha


def _changed(previous: dict[str, object], live: dict[str, object]) -> bool:
    """The file's bytes differ from what the previous record hashed. A record
    with no hash cannot be compared and counts as unchanged (take the live one)."""
    return bool(previous.get("sha256")) and previous.get("sha256") != live["sha256"]


def _old_records(recorded: object, key: str) -> dict[str, dict[str, object]] | None:
    """A manifest's previous records for one list key, by `key` field, or None
    when there is no list (a manifest that predates the feature)."""
    if not isinstance(recorded, list):
        return None
    out: dict[str, dict[str, object]] = {}
    for raw in cast(list[object], recorded):
        if isinstance(raw, dict):
            rec = cast(dict[str, object], raw)
            name = str(rec.get(key, ""))
            # A temp name an older render recorded is dropped, never kept: the
            # copy it belonged to has since been renamed into place (A82 item 1).
            if not store.is_temp_name(Path(name).name):
                out[name] = rec
    return out


def kept_subagent_records(session_dir: Path, recorded: object) -> list[dict[str, object]]:
    """The sub-agent records a manifest should carry, given what it carried
    before (W-20260929-A82, A88; ruling: Gavin, 2026-09-29, F3).

    ONE RULE, read by the manifest writer AND by `folder_is_current`, so every
    writer (`ccw build`, a storing sweep, `ccw archive --to`, `ccw repair`)
    inherits it. A sub-agent whose bytes changed WITHOUT growing, or that
    vanished, keeps its OLD record: ccw only ever replaces a sub-agent with a
    larger one and never deletes one, so anything else is a change ccw did not
    make, and re-recording it would erase the only evidence. A grown sub-agent
    is adopted (a live resume). New sub-agents are added.
    (tests/test_writers_keep_evidence.py)"""
    old = _old_records(recorded, "agent_id")
    if old is None:
        return subagent_records(session_dir)
    out: list[dict[str, object]] = []
    seen: set[str] = set()
    for agent_id, jsonl in _subagent_files(session_dir):
        data = jsonl.read_bytes()
        rec: dict[str, object] = {
            "agent_id": agent_id,
            "sha256": store.sha256_hex(data),
            "bytes": len(data),
        }
        seen.add(agent_id)
        prev = old.get(agent_id)
        if prev is not None and _changed(prev, rec) and not _appended(data, prev):
            out.append(prev)
        else:
            out.append(rec)
    out.extend(rec for agent_id, rec in old.items() if agent_id not in seen)
    return out


def kept_companion_records(
    session_dir: Path, name: str, recorded: object
) -> list[dict[str, object]]:
    """The companion records a manifest should carry for one companion
    directory, given what it carried before. Same rule and reason as
    `kept_subagent_records`, stricter: every companion file is written with
    `store.write_if_absent`, so ccw NEVER rewrites or deletes one, and a changed
    or vanished file always keeps its OLD record. New files are added."""
    live = companion_records(session_dir, name)
    old = _old_records(recorded, "name")
    if old is None:
        return live
    out: list[dict[str, object]] = []
    seen: set[str] = set()
    for rec in live:
        relative = str(rec["name"])
        seen.add(relative)
        prev = old.get(relative)
        out.append(prev if prev is not None and _changed(prev, rec) else rec)
    out.extend(rec for relative, rec in old.items() if relative not in seen)
    return sorted(out, key=lambda record: str(record["name"]))


def write_sidecar_notice(
    session_dir: Path, scan: sidecars.SidecarScan, refused: Sequence[str]
) -> bool:
    """Record what was found beside this session that nothing copied. Returns
    True when the file changed, which is what the callers use to decide whether
    to log and alert.

    NO TIMESTAMP, and that is load-bearing rather than an omission. A body that
    differs on every run can never be skipped by `write_if_changed`, so every
    session folder would carry today's mtime whatever day its session actually
    happened - which is ticket 37 Part A, in a new place.

    A clean session gets NO FILE, so 22,000 folders do not each gain an empty
    JSON. But a session that once had an anomaly keeps its notice and has it
    rewritten to empty lists when the anomaly goes: this module has no deletion
    primitive (R4), and an empty notice is better evidence than a missing one
    anyway. It says "checked, clean now"; absence says nothing at all.
    """
    path = session_dir / SIDECAR_NOTICE
    if not scan.has_anomaly and not refused and not path.is_file():
        return False
    scan = sidecars.with_twins(scan)
    body: dict[str, object] = {
        "schema": 1,
        "unarchived": list(scan.unknown),
        "unknown_inside_subagents": list(scan.unknown_inside_subagents),
        "refused": sorted(refused),
    }
    payload = json.dumps(body, sort_keys=True, indent=2).encode("utf-8") + b"\n"
    return store.write_if_changed(path, payload)


def read_sidecar_notice(session_dir: Path) -> dict[str, object] | None:
    """The notice as `ccw doctor` and `ccw status` read it, or None when a folder
    has none. Any doubt (unreadable, not an object) reads as None: a health check
    must not turn a malformed file into a second kind of alarm."""
    try:
        parsed = json.loads((session_dir / SIDECAR_NOTICE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return cast(dict[str, object], parsed) if isinstance(parsed, dict) else None


def write_stranded_sidecars(archive_root: Path, source_dir: Path) -> SidecarCopy:
    """A sidecar dir whose transcript is nowhere, copied under `_not-sessions/`.

    Ruling (d), 2026-09-06. 91 such dirs exist in the live source tree and 39
    hold `tool-results/`, 0.9 MB in total. Nothing else can carry them: the
    archive is organised by session, and their session is not there.

    THE DIR NAME IS A LABEL, NEVER AN IDENTITY (F4). It looks like a uuid and it
    is not being trusted as one - the entire reason these are stranded is that
    the file which would have proved the identity is absent. `stranded.json`
    records the name and the reason so a later reader is not left guessing why a
    folder full of tool output is filed under no session.
    """
    target = archive_root / NOT_SESSIONS_LABEL / STRANDED_DIR / build.component(source_dir.name)
    make_folder(archive_root, target)
    copied = _mirror_tree(target, source_dir)
    note = {
        "schema": 1,
        "dir_name": source_dir.name,
        "reason": "no transcript found beside this dir",
    }
    store.write_if_changed(
        target / _STRANDED_NOTE,
        json.dumps(note, sort_keys=True, indent=2).encode("utf-8") + b"\n",
    )
    return copied


def write_stranded_file_history(archive_root: Path, source_dir: Path) -> SidecarCopy:
    """File-history snapshots whose session the archive does not hold (39b).

    42 of the live 1,056 are in this state, and the reason matters: their session
    left `~/.claude/projects` before the archive ever saw it, so there is no folder
    to nest under and no transcript to decide identity from. The same call ticket
    38's ruling (d) made for a stranded sidecar applies here for the same reason -
    the directory name is recorded as a LABEL and is never used to invent a session
    folder (F4), because the file that would have proved the identity is the exact
    thing that is missing.
    """
    target = (
        archive_root
        / NOT_SESSIONS_LABEL
        / STRANDED_FILE_HISTORY_DIR
        / build.component(source_dir.name)
    )
    make_folder(archive_root, target)
    copied = _mirror_tree(target, source_dir)
    note = {
        "schema": 1,
        "dir_name": source_dir.name,
        "reason": "no archived session holds this id",
    }
    store.write_if_changed(
        target / _STRANDED_NOTE,
        json.dumps(note, sort_keys=True, indent=2).encode("utf-8") + b"\n",
    )
    return copied


class ArchivedCopyDiffers(OSError):
    """The folder holds a session file, but not the bytes the catalog names, and
    the vault cannot answer either (#13012: a write the network drive damaged)."""

    def __init__(self, directory: Path, jsonl: Path, sha256: str) -> None:
        super().__init__(
            errno.EIO,
            f"no bytes for {sha256[:12]}.jsonl in the vault, and the archived copy differs",
            str(jsonl),
        )
        self.directory = directory


def read_payload(
    config: Config,
    *,
    label: str,
    first_ts: str | None,
    session_uuid: str | None,
    short: str,
    sha256: str,
) -> bytes:
    """One session's JSONL, preferring the archive over the store (slice 19l).

    THE reader. `store.get` was the read path in four places - render, build and
    share twice - so retiring `objects/` would have broken every one of them
    independently. A fence in tests/test_archive_reads.py keeps it at one.

    THE READ IS VERIFIED, NOT TRUSTED. The catalog names a session by sha256 and
    the archive holds a file; a file sitting in the right folder is not evidence
    that it IS that session. Serving it unchecked would be identity-by-location,
    the same class as F1's identity-by-size with a different cheap proxy. So the
    bytes are hashed against the hash the caller named, and a mismatch falls back
    to the store rather than being served.

    When the store cannot answer either, this RAISES. That is the conservative
    branch (R5/F7) and it matters most after `objects/` retires, when there is no
    fallback left: refusing is recoverable, serving the wrong session silently is
    the failure this project exists to prevent.
    """
    if config.archive_root is not None:
        stem = build.session_stem(session_uuid, short)
        directory = build.archive_dir(
            config.archive_root,
            label,
            first_ts,
            session_uuid,
            config.archive_timezone,
            fallback_stem=stem,
        )
        candidate = directory / f"{stem}{_JSONL_SUFFIX}"
        if candidate.is_file():
            data = candidate.read_bytes()
            if store.sha256_hex(data) == sha256:
                return data
            # Mismatch: the archive holds SOMETHING, but not the session asked
            # for. Fall through to the store, which is still authoritative while
            # it exists; once it does not, the get below raises and says so.
            try:
                return store.get(config.root, sha256)
            except OSError as exc:
                raise ArchivedCopyDiffers(directory, candidate, sha256) from exc
    return store.get(config.root, sha256)


# How long a writer waits for another writer of the SAME session to finish its
# JSONL decision and write (W-20260929-A104). The held section is one compare
# and at most one file write, seconds on the share for the largest sessions.
# A checked write (#13012) reads the file back and may write it 3 times: about
# 25 s for a 225 MB session on the network drive, measured 25 Dec 2026.
_SESSION_LOCK_WAIT_S = 120.0
_SESSION_LOCK_POLL_S = 0.05
_PLAIN_STEM = re.compile(r"[A-Za-z0-9-]+")


@contextmanager
def session_lock(warehouse_root: Path | None, stem: str) -> Generator[None]:
    """Hold `locks/archive-<stem>` in the WAREHOUSE root (local disk, never the
    share) around one session's JSONL replace-if-larger decision and write
    (W-20260929-A104; ruling: Gavin, option C).

    The capture lock is per payload HASH, so two captures of one session with
    different payloads ran at once, and both could decide "no file / mine is
    larger" before either wrote: the older payload could land last. With every
    JSONL writer (`write_source`, `write_session_folder`) deciding under this
    one per-session lock, the larger payload always wins whatever order they
    arrive in (tests/test_capture_session_race.py::
    test_two_captures_of_one_session_end_on_the_newer_payload).

    `store.acquire_lock` is a flock, which is per descriptor and so NOT
    re-entrant: it is taken here, inside the two writers, and nowhere around
    them. `warehouse_root` None (a caller with no warehouse, such as a test of the
    folder writer alone) takes no lock; every caller in `src/` passes it, which
    tests/test_capture_session_race.py::test_every_product_caller_passes_the_warehouse_root
    fences. A payload uuid that is not a plain token
    is locked by its hash. Waits up to `_SESSION_LOCK_WAIT_S`, then raises
    TimeoutError, the conservative branch (R5): the caller's own error path
    reports it and nothing is written.
    """
    if warehouse_root is None:
        yield
        return
    token = stem if _PLAIN_STEM.fullmatch(stem) else store.sha256_hex(stem.encode())[:32]
    name = f"archive-{token}"
    deadline = time.monotonic() + _SESSION_LOCK_WAIT_S
    while not store.acquire_lock(warehouse_root, name):
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"archive session lock {name} still held after {_SESSION_LOCK_WAIT_S:.0f} s"
            )
        time.sleep(_SESSION_LOCK_POLL_S)
    try:
        yield
    finally:
        store.release_lock(warehouse_root, name)


def write_source(
    archive_root: Path,
    label: str,
    data: bytes,
    timezone: str,
    *,
    warehouse_root: Path | None = None,
    fallback_stem: str,
) -> Path:
    """Write ONLY the session's JSONL into its archive folder, and nothing else.

    The durability half of write_session_folder, split out so the HOOK can run
    it synchronously before it returns (slice 19k). Rendering is left to the
    detached child, exactly as it is for a projection today: durable write
    first, rendering second.

    That split is what makes `objects/` retirable at all. While the archive got
    its JSONL from the render child, a child that never ran - a crash, a kill, a
    full disk, an OS that declined the spawn - would have meant a session that
    existed only in `~/.claude`. The content-addressed store is what makes the
    current design safe, so whatever replaces it has to take the same job on.
    """
    meta = parse_session(data)
    directory = build.archive_dir(
        archive_root, label, meta.first_ts, meta.session_uuid, timezone,
        fallback_stem=fallback_stem,
    )
    make_folder(archive_root, directory)
    stem = meta.session_uuid or fallback_stem
    jsonl = directory / f"{stem}{_JSONL_SUFFIX}"
    with session_lock(warehouse_root, stem):
        _replace_if_larger(jsonl, data)
    return jsonl


def _replace_if_larger(jsonl: Path, data: bytes) -> None:
    """`write_source`'s JSONL rule, run under `session_lock`."""
    if not jsonl.exists():
        store.atomic_write(jsonl, data, check=True)
        return
    # The LARGER-wins half of write_session_folder's rule: size answers "which
    # of two payloads known to differ is larger", never "are these the same
    # bytes" (R1 as amended 2026-08-02). An equal-or-smaller offer is left
    # alone here - correctness does not depend on that being right, because
    # this is only the hook's synchronous durability write; write_session_folder
    # runs afterward on the SAME bytes and is the one that decides what
    # actually renders (including, since 2026-08-23, an equal-size CONTENT
    # mismatch), so this function's own equal-size behaviour is deliberately
    # not held to that finer rule (STALE COMMENT FIXED 2026-08-23 - this used
    # to claim it followed write_session_folder's rule "exactly", which
    # stopped being true the moment that function's rule got finer than this
    # one's).
    if len(data) > jsonl.stat().st_size:
        store.atomic_write(jsonl, data, check=True)
        return
    held = jsonl.read_bytes()
    if store.only_zeroed(held, data):
        _heal(jsonl, data)
    elif grew_after_trimming(held, data):
        store.atomic_write(jsonl, data, check=True)


def _heal(jsonl: Path, data: bytes) -> None:
    """Replace a transcript whose archived copy lost blocks to zeros (#13012), and
    say so. The caller has asked `store.only_zeroed`: every byte the damaged copy
    still holds is in `data`, so nothing is set aside."""
    store.atomic_write(jsonl, data, check=True)
    store.note_write_fault(f"healed: {jsonl}: blocks of zeros replaced from the same session")


def write_not_a_session(archive_root: Path, data: bytes, *, stem: str) -> Path:
    """Rescue a payload that is NOT a session into the archive's reserved home.

    Ruling (a) as narrowed by ticket 21: a file is a session when it carries a
    `sessionId` and no `agentId`. The 7 workflow journals carry neither, and
    neither do the 2 Cursor transcripts measured in the legacy exporter tree on
    2026-08-04. They exist in exactly one place, so they are KEPT; they are not
    sessions, so they cannot be given a session folder, whose name is a pure
    function of a sessionId and a first timestamp that neither of them has. Two
    such payloads would otherwise both compute `undated_session/session.jsonl`
    and the larger would silently displace the smaller.

    The filename is CONTENT-ADDRESSED, which buys two properties at once: a
    re-import writes the same path rather than a second copy, and two unrelated
    payloads cannot collide. That is identity from BYTES, not from a path (F4);
    the trailing stem is decoration for whoever reads `ls`, and nothing reads it
    back.
    """
    directory = archive_root / NOT_SESSIONS_LABEL / IMPORTED_DIR
    make_folder(archive_root, directory)
    target = directory / f"{store.sha256_hex(data)[:12]}_{stem}{_JSONL_SUFFIX}"
    if not target.exists():
        store.atomic_write(target, data, check=True)
    return target


def history_snapshot_path(archive_root: Path, data: bytes) -> Path:
    """Where a whole-file snapshot of these exact `history.jsonl` bytes lives.

    Pure path computation, no I/O beyond the hash: `ccw doctor` calls this on
    every run just to check whether the live file is already protected, and a
    health check must not create the thing it is asking about.
    """
    return (
        archive_root
        / NOT_SESSIONS_LABEL
        / HISTORY_SNAPSHOTS_DIR
        / f"{store.sha256_hex(data)[:12]}{_JSONL_SUFFIX}"
    )


def write_history_snapshot(archive_root: Path, data: bytes) -> Path:
    """Rescue the CURRENT `~/.claude/history.jsonl` bytes into the archive (39c).

    Whole-file and content-addressed, the same shape as `write_not_a_session`
    above and for the same reason: the filename IS the hash, so `exists()`
    genuinely means "these are the same bytes" (F1/F4) and an exists()-only
    check is correct rather than a shortcut. No stem is needed - only one kind
    of content ever lands under `HISTORY_SNAPSHOTS_DIR`.

    This is the BACKSTOP for a later per-session split of the same file (ticket
    39, slice 39d onward): it catches whatever a session-id join can never
    reach - rows with no archived session, future format drift in the source
    file, and any bug in the split itself - by keeping the whole thing exactly
    as Claude Code wrote it.
    """
    target = history_snapshot_path(archive_root, data)
    make_folder(archive_root, target.parent)
    if not target.exists():
        store.atomic_write(target, data, check=True)
    return target


# The per-session slice of `history.jsonl` (ticket 39d), a sibling of
# `<uuid>.jsonl` rather than a companion directory: there is exactly one of
# these per session, never a list of files, so it cannot reuse
# COMPANION_MANIFEST_KEYS' list-of-records shape and gets its own small one.
PROMPTS_FILE = "prompts.jsonl"


def split_history_by_session(data: bytes) -> dict[str, bytes]:
    """Group `history.jsonl`'s raw lines by the sessionId each one carries.

    Parses each line ONLY to read `sessionId` for routing; the bytes returned
    per session are the ORIGINAL LINES, verbatim and concatenated in file
    order. Nothing round-trips through `json.dumps` - unicode escaping, key
    order and float formatting all drift, and the whole point of the split is
    that a reader can diff a `prompts.jsonl` line against the source file and
    find it byte-for-byte, not a re-encoding of it.

    A line that fails to parse, is not a JSON object, or carries no string
    `sessionId` is skipped (best-effort, R10): this function is pure and
    reports nothing itself, a caller counts skips if it wants to.
    """
    grouped: dict[str, list[bytes]] = {}
    for line in data.splitlines(keepends=True):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        session_id = cast(dict[str, object], row).get("sessionId")
        if isinstance(session_id, str) and session_id:
            normalized = line if line.endswith(b"\n") else line + b"\n"
            grouped.setdefault(session_id, []).append(normalized)
    return {uuid: b"".join(lines) for uuid, lines in grouped.items()}


# Where Claude Code externalises a pasted value's text, keyed by its own content
# hash (39e). A `history.jsonl` row's `pastedContents` entry is either INLINED
# (`{"id":..,"type":"text","content": <the text>}`, already covered by the 39c
# snapshot and the 39d split) or EXTERNALISED
# (`{"id":..,"type":"text","contentHash": <16-hex>}`), whose text lives ONLY
# here. 272 of roughly 2,186 real externalised references are already missing
# from this store on the machine this was measured on - a pre-existing,
# unrecoverable loss this module cannot undo, only report (see
# sweep._gather_pastes).
PASTE_CACHE_DIR = "paste-cache"


def paste_hashes_by_session(data: bytes) -> dict[str, frozenset[str]]:
    """Group `history.jsonl`'s referenced paste-cache content hashes by sessionId.

    A second pass over the SAME bytes `_process_history` already read once from
    disk (one disk read is still shared - only the JSON-parse loop repeats).
    Deliberately kept SEPARATE from `split_history_by_session` rather than
    folded into it: that function already shipped and was red-teamed in 39d,
    and the saving from merging the two loops is negligible at measured
    real-world size (a whole-file parse costs a fraction of a second).

    Only the EXTERNALISED shape (`{"id":..,"type":..,"contentHash": <str>}`)
    contributes a hash. The INLINED shape (`{"id":..,"type":..,"content": <str>}`)
    needs no paste-cache lookup at all - its text is already in `history.jsonl`,
    already covered by the 39c snapshot and the 39d split.

    A SHARED HASH LANDS UNDER EVERY SESSION THAT REFERENCED IT: two different
    sessions can paste the same clipboard content, and each session's own
    `pastes/` folder gets its own copy (companion writers are per-folder, never
    shared storage). Malformed rows are skipped, best-effort, the same as
    `split_history_by_session` (R10): this function is pure and reports
    nothing itself.
    """
    grouped: dict[str, set[str]] = {}
    for line in data.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        session_id = cast(dict[str, object], row).get("sessionId")
        pasted = cast(dict[str, object], row).get("pastedContents")
        if not (isinstance(session_id, str) and session_id and isinstance(pasted, dict)):
            continue
        hashes: set[str] = set()
        for entry in cast(dict[str, object], pasted).values():
            if isinstance(entry, dict):
                content_hash = cast(dict[str, object], entry).get("contentHash")
                if isinstance(content_hash, str) and content_hash:
                    hashes.add(content_hash)
        if hashes:
            grouped.setdefault(session_id, set()).update(hashes)
    return {uuid: frozenset(hashes) for uuid, hashes in grouped.items()}


def write_prompts(session_dir: Path, data: bytes) -> bool:
    """Write this session's slice of `history.jsonl` into its archive folder.

    `store.write_if_changed`, deliberately NOT `write_if_absent`: unlike the
    content-addressed whole-file snapshot, this file's own name is fixed
    (`prompts.jsonl`), so a later fix to the extraction - a parsing bug, a new
    field to key on - must be able to legitimately rewrite it. The snapshot
    stays the one thing in this pair that is never rewritten; this is the one
    allowed to be wrong and fixed later, exactly as the ticket's own design
    notes state.
    """
    wrote = store.write_if_changed(session_dir / PROMPTS_FILE, data, check=True)
    if wrote:
        mark_dirty(session_dir)
    return wrote


def _yields_to_twin(target: Path, source: Path | None, data: bytes) -> bool:
    """True when `target` already holds a copy and `source` is not the session's
    newest file of that name (#10257): with a sidecar dir in 2 project dirs, each
    pass would otherwise put its own copy over the other's, every night."""
    if source is None:
        return False
    try:
        held = target.read_bytes()
    except OSError:
        return False
    return held != data and not sidecars.is_newest(source)


def write_custom_title(session_dir: Path, data: bytes, *, source: Path | None = None) -> bool:
    """Write this session's `custom-title.json` into its archive folder.

    `store.write_if_changed`, same reasoning as `write_prompts`: a rename is a
    legitimate later update to a FIXED-name file, not a second source to refuse
    under R5 - the archive should hold the session's LATEST title, not its
    first. A MIRROR under the same flat name, at the session folder's own top
    level, the same layout `manifest.json`/`sidecars.json`/`prompts.jsonl`
    already use - it is one small file per session, never a subfolder.
    `source` is the file `data` came from, for `_yields_to_twin`.
    """
    if _yields_to_twin(session_dir / CUSTOM_TITLE_FILE, source, data):
        return False
    wrote = store.write_if_changed(session_dir / CUSTOM_TITLE_FILE, data, check=True)
    if wrote:
        mark_dirty(session_dir)
    return wrote


MEMORY_LATEST_DIR = "_memory"
MEMORY_HISTORY_DIR = "_memory-history"
_MEMORY_VERSION_HEX = 12


@dataclass(frozen=True)
class MemoryCopy:
    """What one project's memory pass did: latest copies written, history
    versions added, and any file it could not read or keep (F6)."""

    written: int
    versions: int
    errors: tuple[str, ...]


def memory_files(memory_dir: Path) -> list[Path]:
    """Every regular file under a project's `memory/`, Finder files and links
    skipped. An unreadable or missing dir is an empty list (DESIGN 12)."""
    try:
        found = sorted(memory_dir.rglob("*"))
    except OSError:
        return []
    return [
        p
        for p in found
        if p.is_file()
        and not p.is_symlink()
        and not any(part in sidecars.IGNORED for part in p.relative_to(memory_dir).parts)
    ]


MEMORY_NOT_SESSIONS_DIR = "memory"
MEMORY_SHARED_PREFIX = "_from-"


def _memory_version(
    archive_root: Path, base: Path, rel: Path, data: bytes
) -> tuple[bool, str | None]:
    """Keep these bytes as one version: `_memory-history/<rel>/<sha12><suffix>`.

    Content-addressed and `write_if_absent`, so a version once kept is never
    rewritten. A `refused` here means two different payloads hashed to one short
    name, which is reported, never resolved by overwriting (R5)."""
    name = store.sha256_hex(data)[:_MEMORY_VERSION_HEX] + rel.suffix
    target = base / MEMORY_HISTORY_DIR / rel / name
    make_folder(archive_root, target.parent)
    outcome = store.write_if_absent(target, data)
    if outcome == "refused":
        return False, f"{rel}: history version {name} holds different bytes"
    return outcome == "wrote", None


def memory_base(archive_root: Path, label: str | None, source_dir_name: str) -> Path:
    """The folder that holds a project's `_memory/` and `_memory-history/`.

    Its label folder when the catalog names one. Otherwise
    `_not-sessions/memory/<source dir name>/`: never a guessed label (R5), and
    never left uncopied either, since the memory may be the only copy."""
    if label is None:
        return (
            archive_root
            / NOT_SESSIONS_LABEL
            / MEMORY_NOT_SESSIONS_DIR
            / build.component(source_dir_name)
        )
    return archive_root / build.component(label)


def archive_project_memory(
    base: Path, memory_dir: Path, sub: str = "", *, archive_root: Path
) -> MemoryCopy:
    """Copy one project's Claude Code memory under `base` (see `memory_base`).

    `sub` nests this source under `_memory/<sub>/` and `_memory-history/<sub>/`,
    for a second project dir that shares the label (`MEMORY_SHARED_PREFIX`).

    THE RULING (principal, 2026-11-02, Q4 option 1): keep the latest copy AND
    every version ever seen, and never remove anything from the archive when a
    file or the whole `memory/` folder is deleted at the source. So this only
    ever adds: nothing here deletes, and a missing source file is simply not
    visited. The latest copy is overwritten only AFTER the bytes it holds are
    safe in the history, so even a latest copy whose version was never recorded
    cannot be the thing that loses one.
    """
    written = versions = 0
    errors: list[str] = []
    for source in memory_files(memory_dir):
        rel = Path(sub) / source.relative_to(memory_dir) if sub else source.relative_to(memory_dir)
        try:
            data = source.read_bytes()
            latest = base / MEMORY_LATEST_DIR / rel
            if latest.is_file():
                current = latest.read_bytes()
                if current == data:
                    continue
                added, problem = _memory_version(archive_root, base, rel, current)
                versions += added
                if problem:
                    errors.append(problem)
                    continue
            added, problem = _memory_version(archive_root, base, rel, data)
            versions += added
            if problem:
                errors.append(problem)
                continue
            make_folder(archive_root, latest.parent)
            written += store.write_if_changed(latest, data, check=True)
        except OSError as exc:  # noqa: PERF203 - one bad file never costs the rest
            errors.append(f"{rel}: {exc}")
    return MemoryCopy(written, versions, tuple(errors))


def write_session_file(
    session_dir: Path, name: str, data: bytes, *, source: Path | None = None
) -> bool:
    """Copy one of `sidecars.PLAIN_FILES` into this session's archive folder.

    `store.write_if_changed`, the same reasoning as `write_custom_title`:
    Claude Code rewrites these in place, so the archive keeps the latest. No
    manifest record, so `verify_folder` never checks it and the rebuilder never
    deletes it (it is not in GENERATED_NAMES, R4). The name must be on the list,
    which keeps this from ever becoming a way to overwrite the manifest, the
    payload or anything outside the folder.
    """
    if name not in sidecars.PLAIN_FILES:
        raise ValueError(f"{name!r} is not a plain-file sidecar")
    if _yields_to_twin(session_dir / name, source, data):
        return False
    return store.write_if_changed(session_dir / name, data, check=True)


def write_precompact(session_dir: Path, data: bytes, *, source: Path | None = None) -> bool:
    """Keep one copy of `precompact.json`: the latest beside the transcript, and
    this version under `precompact-history/<sha12>.json`. Returns True when
    either was written.

    The file is a compaction Claude Code has computed and not yet applied, and
    it is removed once applied, so the only chance to keep a version is the pass
    that sees it. Bytes that do not parse as JSON are a rewrite caught mid-way:
    nothing is written, and the next pass picks up the finished file.

    The history is `write_if_absent`, so a version once kept is never rewritten;
    a `refused` there means two payloads share a 12-hex name, and it is raised
    as ValueError for the caller to log (R5, F6). No manifest key, so no
    re-render (the classifier precedent).
    """
    try:
        json.loads(data)
    except ValueError:
        return False
    name = store.sha256_hex(data)[:_PRECOMPACT_VERSION_HEX] + ".json"
    history = session_dir / PRECOMPACT_HISTORY_DIR
    make_below(session_dir, history)
    outcome = store.write_if_absent(history / name, data)
    if outcome == "refused":
        raise ValueError(f"{PRECOMPACT_HISTORY_DIR}/{name} holds different bytes")
    if _yields_to_twin(session_dir / PRECOMPACT_FILE, source, data):
        return outcome == "wrote"
    latest = store.write_if_changed(session_dir / PRECOMPACT_FILE, data, check=True)
    return latest or outcome == "wrote"


def copy_model_calls(session_dir: Path, source_dir: Path) -> SidecarCopy:
    """Mirror `subagents/model-calls/` into `<session folder>/model-calls/`.

    NOT under the archive's `subagents/`: its lines carry
    `agentId: "model-calls"`, so anything that walked that tree as sub-agents
    would file it as one. Here it is opaque bytes.

    THE RECORD GROWS while its session runs (3 lines per model call), so the
    rule is the sub-agent growth rule, not `write_if_absent`: absent is
    written; the same bytes are unchanged; a LONGER file whose first
    <archived bytes> hash to the archived copy replaces it (R1: the hash
    decides, size only picks which bytes to hash); anything else is kept
    beside it as a version (`_write_version`), never over it (R5).
    """
    destination = session_dir / MODEL_CALLS_DIR
    try:
        candidates = sorted(source_dir.rglob("*"))
    except OSError as exc:
        return SidecarCopy(errors=(f"{source_dir.name}: {type(exc).__name__}: {exc}",))
    written = unchanged = 0
    refused: list[str] = []
    errors: list[str] = []
    for source in candidates:
        relative = source.relative_to(source_dir)
        if any(part in sidecars.IGNORED for part in relative.parts):
            continue
        try:
            if not source.is_file():
                continue
            outcome = _grow_one(destination, relative, source.read_bytes())
        except (OSError, ValueError) as exc:  # noqa: PERF203 - R10: name it and carry on
            errors.append(f"{relative.as_posix()}: {type(exc).__name__}: {exc}")
            continue
        if outcome == "wrote":
            written += 1
        elif outcome == "unchanged":
            unchanged += 1
        else:
            refused.append(relative.as_posix())
    return SidecarCopy(written, unchanged, tuple(refused), tuple(errors))


def copy_workflow_files(session_dir: Path, source_dir: Path) -> SidecarCopy:
    """Copy what `subagents/workflows/` holds beside its sub-agents, today each
    run's `journal.jsonl`, into the session's own `workflows/` folder (#13052).

    A journal is one line per step of a workflow run, no session. Copied like
    every file there: listed in the manifest, and a journal that grew is kept
    beside the first copy, never over it (`_write_one`).
    """
    copied = _mirror_tree(
        session_dir / WORKFLOWS_DIR,
        source_dir,
        wanted=lambda name: not sidecars.subagent_child_is_known(name),
    )
    if copied.written:
        mark_dirty(session_dir)
    return copied


def copy_session_extras(session_dir: Path, sidecar_dir: Path) -> dict[str, SidecarCopy]:
    """The two 2026-12-09 siblings, for one session: `subagents/model-calls/`
    and `precompact.json` (record #10228), and since 2026-12-25 the files a
    workflow run leaves beside its sub-agents (#13052). ONE implementation the hook, the
    sweep and the stranded pass all call (R9). Keyed by sidecar name, each
    copy's items relative to it, the shape every other copier reports in, so
    the callers log and fold them exactly as they do `tool-results/`.

    Never raises for an unreadable source (R10): the error comes back in the
    copy's `errors` for the caller to log, and the other sidecar still runs."""
    out: dict[str, SidecarCopy] = {}
    calls = sidecar_dir / SUBAGENTS_DIR / MODEL_CALLS_DIR
    try:
        has_calls = calls.is_dir()
    except OSError as exc:
        out[MODEL_CALLS_DIR] = SidecarCopy(errors=(f"{type(exc).__name__}: {exc}",))
        has_calls = False
    if has_calls:
        out[MODEL_CALLS_DIR] = copy_model_calls(session_dir, calls)
    runs = sidecar_dir / SUBAGENTS_DIR / WORKFLOWS_DIR
    try:
        if runs.is_dir():
            out[WORKFLOWS_DIR] = copy_workflow_files(session_dir, runs)
    except OSError as exc:
        out[WORKFLOWS_DIR] = SidecarCopy(errors=(f"{type(exc).__name__}: {exc}",))
    pending = sidecar_dir / PRECOMPACT_FILE
    try:
        if pending.is_file():
            wrote = write_precompact(session_dir, pending.read_bytes(), source=pending)
            out[PRECOMPACT_FILE] = SidecarCopy(written=int(wrote), unchanged=int(not wrote))
    except (OSError, ValueError) as exc:
        out[PRECOMPACT_FILE] = SidecarCopy(errors=(f"{type(exc).__name__}: {exc}",))
    return out


def _grow_one(destination_dir: Path, relative: Path, data: bytes) -> str:
    """`_write_one` with the append rule in place of `write_if_absent`."""
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"a sidecar path may not escape its session folder: {relative}")
    target = destination_dir / relative
    make_below(destination_dir.parent, target.parent)
    try:
        held = target.read_bytes()
    except FileNotFoundError:
        return store.write_if_absent(target, data)
    except OSError:
        return "refused"  # cannot tell what is there: never overwrite it
    if held == data:
        return "unchanged"
    if len(data) > len(held) and store.sha256_hex(data[: len(held)]) == store.sha256_hex(held):
        store.atomic_write(target, data, check=True)
        return "wrote"
    return _write_version(target, data)


def custom_title_record(session_dir: Path) -> dict[str, object]:
    """This session's `custom-title.json` as the manifest records it.

    Same shape as `prompts_record`: `present: False` when this session was
    never renamed, so a reader can tell "no title" from "this manifest
    predates the feature" the way every other DESIGN 6 key already does.
    """
    path = session_dir / CUSTOM_TITLE_FILE
    if not path.is_file():
        return {"present": False}
    payload = path.read_bytes()
    return {
        "present": True,
        "sha256": store.sha256_hex(payload),
        "bytes": len(payload),
    }


def prompts_record(session_dir: Path) -> dict[str, object]:
    """This session's `prompts.jsonl` as the manifest records it.

    Always a manifest key once this feature ships, never a `loss` amendment
    (DESIGN 6): `present: False` when this session has none (a session that
    predates `history.jsonl` tracking, or simply has no matching rows), so a
    reader can tell "no prompts" from "this manifest predates the feature"
    (`manifest.get('prompts') is None`) the same way `subagents`/companions
    already draw that line with `[]` versus a missing key.
    """
    path = session_dir / PROMPTS_FILE
    if not path.is_file():
        return {"present": False}
    payload = path.read_bytes()
    return {
        "present": True,
        "sha256": store.sha256_hex(payload),
        "bytes": len(payload),
        "lines": payload.count(b"\n"),
    }


def _current_manifest(
    directory: Path, source_hash: str, options: render.RenderOptions
) -> dict[str, object] | None:
    """The shared core of "does `directory` already reflect this exact payload,
    these render options, this renderer version" - the part `folder_is_current`
    (archive folders, which also carry a sub-agent list) and `pages_are_current`
    (the old `projections/` tree, which never does) both need. Returns the
    parsed manifest on a match rather than `True`, so a caller that also needs
    to check `subagents` does not read `manifest.json` twice.

    ANY DOUBT RETURNS None. A missing file, no manifest, an unreadable one, or
    a manifest missing a key all mean "rebuild" - the same conservative
    direction R5 takes everywhere else in this module. That is also what makes
    this safe under an interrupted run: `iter_projection_files` yields
    `manifest.json` LAST, so a kill mid-write leaves fresh pages beside the OLD
    manifest, whose `source_hash` will not match and is read here as "rebuild",
    never as "done".

    Four independent things must all hold, because any one being false means
    the folder is not what it claims to be:
      - All five `GENERATED_NAMES` files are actually present. A manifest that
        still looks current says nothing about its FOUR SIBLINGS: deleting
        `transcript.md` alone and re-running `ccw build --rebuild` must still
        restore it, which trusting the manifest in isolation would have
        silently stopped doing (found by a real regression in this ticket's
        own test run, 2026-08-18 - not reasoned out in advance).
      - `source_hash`: the payload itself has not changed.
      - `config`: the RenderOptions used have not changed.
      - `renderer_version`: the page drawing that produced these pages has not
        changed (added by ticket 30 - without it, a `ccw` upgrade would leave
        every existing folder frozen at the old format forever). It is
        `render_version.RENDER_VERSION`, not the package version, since the
        2026-11-22 ruling (Q8: A): a release that draws the same pages redraws
        nothing.
    """
    if not all((directory / name).exists() for name in GENERATED_NAMES):
        return None
    manifest_path = directory / _MANIFEST
    try:
        manifest = cast(dict[str, object], json.loads(manifest_path.read_text(encoding="utf-8")))
    except (FileNotFoundError, ValueError):
        return None
    except OSError as exc:
        # The drive failed, not the folder. It is built again either way, but unsaid, a
        # second failure a moment later read as the first (#1700).
        store.note_write_fault(f"read failed, folder built again: {manifest_path}: {exc}")
        return None
    if manifest.get("source_hash") != source_hash:
        return None
    if manifest.get("config") != asdict(options):
        return None
    if manifest.get("renderer_version") != render_version.RENDER_VERSION:
        return None
    return manifest


def pages_are_current(
    directory: Path, source_hash: str, options: render.RenderOptions
) -> bool:
    """True when `directory`'s five files already reflect this exact payload,
    these render options and this renderer version (ticket 31) - the same
    truth `folder_is_current` answers for an archive folder, minus the
    sub-agent check.

    NOT a weaker version of `folder_is_current` applied somewhere it happens
    to also work - it is the only correct answer for the old `projections/`
    tree, which can never carry sub-agents at all: `write_subagent` only ever
    writes under `archive_root` (it has no `projections/` counterpart), and
    `capture._archive_subagents_of` returns immediately when no archive is
    configured. A projection manifest therefore never has a `subagents` key,
    so calling `folder_is_current` on a projection directory would compare
    `None` against `subagent_records(directory)`'s `[]` and return False on
    every call, unconditionally defeating any skip there.
    """
    return _current_manifest(directory, source_hash, options) is not None


def folder_is_current(
    directory: Path, source_hash: str, options: render.RenderOptions, *, deep: bool = True
) -> bool:
    """True when `directory`'s five files already reflect this exact payload,
    these render options and this renderer version - so rebuilding them would
    produce byte-identical output and the work can be skipped entirely (ticket
    30). Reads only file presence plus `manifest.json`'s bytes; never touches
    the JSONL.

    Everything `pages_are_current` checks, PLUS one more independent thing
    that only an archive folder can ever be asked: `subagents` - no sub-agent
    has been added or removed since this folder's manifest last listed them.
    Without this check a sub-agent captured after its parent's last render
    would never be recorded, and a later deletion of that sub-agent's folder
    would be undetectable by `ccw archive --verify` - the exact "most
    dangerous kind of green" `subagent_records`' own docstring warns about.
    ANY DOUBT RETURNS FALSE, same rule as the shared core.

    `deep=False` (cc-warehouse #8701) skips ONLY the sub-agent and companion
    re-hash, for a folder no writer has marked since the last recorded check
    (`dirty_folders`). Everything else still holds: the five files, the
    transcript's source hash, the options, the renderer version, prompts and
    title, and the listing keys must be present. Only the post-sweep build asks
    for it; `ccw build`, `ccw archive` and capture keep the full check.
    """
    manifest = _current_manifest(directory, source_hash, options)
    if manifest is None:
        return False
    if not deep:
        listing_keys = (*COMPANION_MANIFEST_KEYS.values(), "subagents")
        if not all(isinstance(manifest.get(key), list) for key in listing_keys):
            return False
        return (
            manifest.get("prompts") == prompts_record(directory)
            and manifest.get("custom_title") == custom_title_record(directory)
        )
    # Ticket 38 adds two more of the same shape, for the same reason: a tool
    # result copied in AFTER the last render would never reach the manifest, and
    # its later deletion would then be undetectable forever. Old folders have
    # neither key, so this reads None against [] and returns False, which is the
    # right answer - they DO need the one rebuild that populates them.
    for name, key in COMPANION_MANIFEST_KEYS.items():
        if manifest.get(key) != kept_companion_records(directory, name, manifest.get(key)):
            return False
    # Ticket 39d: a `prompts.jsonl` written by the sweep's split pass AFTER
    # this folder was last rendered must force a rebuild, the same reasoning
    # as the companion loop just above - without this a later deletion of the
    # file would be undetectable too, since nothing else compares it.
    if manifest.get("prompts") != prompts_record(directory):
        return False
    # A `custom-title.json` written after this folder's last render must force
    # a rebuild too, same reasoning as prompts: without this a later rename (or
    # a later deletion of the copied file) would be undetectable.
    if manifest.get("custom_title") != custom_title_record(directory):
        return False
    return manifest.get("subagents") == kept_subagent_records(
        directory, manifest.get("subagents")
    )


def write_session_folder(
    archive_root: Path,
    label: str,
    data: bytes,
    options: render.RenderOptions,
    timezone: str,
    *,
    warehouse_root: Path | None = None,
    fallback_stem: str,
    rebuild: bool = False,
) -> FolderResult:
    """Write one self-contained session folder. Never deletes anything.

    The JSONL is written ONCE and never rewritten: if a file already sits at
    that path, this compares sizes to decide whether the new payload supersedes
    it. Size is legal here under R1 as amended 2026-08-02 - it answers "which of
    two payloads KNOWN to differ is larger", which is a different question from
    "are these the same bytes", and only the latter is reserved to sha256.
    EQUAL size does not license skipping the "are these the same bytes" question
    (ticket 30's flagged case, closed 2026-08-23): a same-size payload with
    different content is refused exactly like a smaller one, never silently
    treated as identical, because size alone cannot show it is not an
    improvement OR a regression.

    A refusal - the new payload is smaller, OR the same size with different
    content - is RECORDED in manifest.json rather than being silent (F6), with
    a reason naming which of the two it was.

    THE PAYLOAD THAT RENDERS IS THE ONE THAT SURVIVED (ticket 29, 2026-08-04).
    Refusing to shrink the JSONL and then rendering the refused bytes over the
    folder's markdown, HTML and manifest left the two halves of a folder
    describing different payloads, which `ccw archive --verify` reports as "JSONL
    does not match manifest source_hash". It was found on real data: one session
    had two copies in the legacy exporter tree, one a strict byte prefix of the
    other, and which one the folder READ AS came down to insertion order. Both
    `build._mirror` and `ccw archive --to` route through here, so this was never
    specific to one verb.

    INCREMENTAL BY DEFAULT (ticket 30): before rendering, this checks whether
    the folder already matches via `folder_is_current` and returns early if so.
    `rebuild=True` bypasses that check unconditionally, mirroring `ccw build
    --rebuild`. The check is skipped on a REFUSAL on purpose: the refusal must
    always be recorded fresh in the manifest (F6), and the surviving payload's
    hash can otherwise still match an older manifest that never named this
    refusal at all.
    """
    if is_subagent(data):
        # REFUSED, loudly. This payload's sessionId is its PARENT'S, so writing
        # it here would name it `<parent-uuid>.jsonl` in the parent's own folder
        # and overwrite the parent whenever the sub-agent is larger - which is
        # the common case at a median 192 KB against 3.7 KB. Sub-agents have
        # their own writer; landing this "somewhere sensible" instead would still
        # put a sub-agent transcript where a session belongs (ticket 21a).
        raise ValueError(
            f"payload is a sub-agent transcript (agentId={agent_id_of(data)}),"
            " not a session; use write_subagent"
        )
    meta = parse_session(data)
    directory = build.archive_dir(
        archive_root,
        label,
        meta.first_ts,
        meta.session_uuid,
        timezone,
        fallback_stem=fallback_stem,
    )
    make_folder(archive_root, directory)
    stem = meta.session_uuid or fallback_stem
    jsonl = directory / f"{stem}{_JSONL_SUFFIX}"

    replaced = False
    refused_smaller = False
    refused_equal_size = False
    # The decision and the write happen under the per-session lock (A104).
    with session_lock(warehouse_root, stem):
        if jsonl.exists():
            existing_bytes = jsonl.read_bytes()
            if len(data) > len(existing_bytes) or grew_after_trimming(existing_bytes, data):
                # Larger, or smaller only because its account-owner lines are gone: it
                # holds every other line of the archived copy, and newer ones.
                store.atomic_write(jsonl, data, check=True)
                replaced = True
            elif len(data) < len(existing_bytes):
                # The conservative branch (R5/F7): keep what is there, and say so.
                refused_smaller = True
            elif store.only_zeroed(existing_bytes, data):
                _heal(jsonl, data)
                replaced = True
            elif data != existing_bytes:
                # F1: equal SIZE must never stand in for equal CONTENT - only the
                # smaller/larger ordering is licensed to read size as an answer at
                # all. A genuine content difference at equal size gets the same
                # conservative branch as "smaller" (R5): the offered bytes cannot
                # be shown to be an improvement, so they are declined, not guessed
                # at (ticket 30's flagged equal-size case, mechanism 2's twin).
                refused_equal_size = True
            # else: identical size AND identical bytes -- the true idempotent
            # no-op. Rewriting them would churn a mtime a backup tool reads, for
            # nothing.
        else:
            store.atomic_write(jsonl, data, check=True)
    refused = refused_smaller or refused_equal_size

    # On a refusal the folder renders from the payload ON DISK, not from the one
    # just declined, so the generated files keep describing the JSONL beside
    # them. `hidden` is re-derived from that payload for the same reason: a
    # truncated re-capture must not be able to decide whether the full session
    # gets markdown. Skipping the render entirely was the obvious alternative and
    # is wrong: the manifest is one of the five files, and the locked oracle test
    # test_a_smaller_payload_is_refused_and_the_refusal_is_recorded protects
    # "must not shrink WITHOUT SAYING SO IN THE MANIFEST". Its letter and its
    # decision agree, so it was not narrowed.
    rendered = jsonl.read_bytes() if refused else data
    hidden = parse_session(rendered).hidden if refused else meta.hidden

    if hidden:
        # Archived, but no markdown or HTML: today's hidden behaviour, preserved
        # deliberately by the 2026-08-02 ruling.
        return FolderResult(
            directory, jsonl, False, replaced,
            refused_smaller=refused_smaller, refused_equal_size=refused_equal_size,
        )

    if not refused and not rebuild:
        source_hash = store.sha256_hex(rendered)
        if folder_is_current(directory, source_hash, options):
            return FolderResult(
                directory, jsonl, True, replaced,
                refused_smaller=refused_smaller, refused_equal_size=refused_equal_size,
                skipped_current=True,
            )

    # STREAMED, one payload at a time. Holding all five at once cost 8.2 GB of
    # traced heap on a 100 MB session, 78x the payload; the real 114 MB object
    # survived the 2026-08-02 migration on a machine that happened to have the
    # RAM. See build.iter_projection_files.
    previous = _previous_manifest(directory)
    for name, payload in build.iter_projection_files(rendered, options):
        if name == _MANIFEST:
            # Written LAST (a pinned invariant since ticket 30, not incidental
            # ordering - see iter_projection_files), and always with the
            # sub-agent list, so a reader can tell "none" from "this manifest
            # predates the feature" (F6).
            payload = _with_subagents(
                payload, kept_subagent_records(directory, previous.get("subagents"))
            )
            payload = _with_companions(payload, directory, previous)
            payload = _with_prompts(payload, directory)
            payload = _with_custom_title(payload, directory)
            if refused_smaller:
                payload = _with_refusal(
                    payload, jsonl.stat().st_size, len(data),
                    "a re-captured payload was smaller than the archived one",
                )
            elif refused_equal_size:
                payload = _with_refusal(
                    payload, jsonl.stat().st_size, len(data),
                    "a re-captured payload was the same size as the archived one"
                    " but had different content",
                )
        store.atomic_write(directory / name, payload)
    return FolderResult(
        directory, jsonl, True, replaced,
        refused_smaller=refused_smaller, refused_equal_size=refused_equal_size,
    )


class ManifestUnreadable(Exception):
    """A folder's existing manifest cannot be read, so no render may replace it
    (W-20260929-A82 item 3). Replacing it would take every record from disk and
    adopt whatever changed; a human restores or removes it first. Every writer
    that meets one HOLDS the folder (`record_hold`) instead of failing its run
    (ruling: Gavin, 2026-09-29)."""

    def __init__(self, directory: Path, message: str) -> None:
        super().__init__(message)
        self.directory = directory


# A writer skipped a folder it must not render over (an unreadable manifest).
# Opens a refusal in `reconcile.open_refusals`, so `ccw repair` re-checks the
# folder every run, counts it and raises its one alert, in or out of its sample.
WRITER_HELD = "writer-held"


def record_hold(warehouse_root: Path, directory: Path, reason: str) -> None:
    """Hand a folder a writer skipped to `ccw repair`'s refusal ledger
    (W-20260929-A82; ruling: Gavin, "treat the folder as held"). Best-effort,
    like every log sink (DESIGN 12)."""
    from cc_warehouse import notify

    notify.append_log_under(
        warehouse_root,
        {
            "at": datetime.now(UTC).isoformat(),
            "status": WRITER_HELD,
            "session": None,
            "project": None,
            "message": f"held, not rendered: {reason}",
            "elapsed_ms": None,
            "session_uuid": directory.name.partition("_")[2],
        },
    )


def _previous_manifest(directory: Path) -> dict[str, object]:
    """The folder's manifest as it stands before this render, or `{}` when there
    is none. An EXISTING manifest that cannot be read, or is not a JSON object,
    raises `ManifestUnreadable`: rendering over it would record every file as it
    now is, which is exactly the damage adoption the kept-record rule exists to
    stop (tests/test_repair_sendback.py::test_an_unreadable_manifest_is_not_replaced_by_build)."""
    path = directory / _MANIFEST
    if not path.exists():
        return {}
    try:
        loaded = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        raise ManifestUnreadable(
            directory, f"{path}: unreadable manifest, not replaced: {exc}"
        ) from exc
    if not isinstance(loaded, dict):
        raise ManifestUnreadable(directory, f"{path}: manifest is not a JSON object, not replaced")
    return cast(dict[str, object], loaded)


DISPLACED_DIR = "displaced"


class _SourceIndex:
    """This session's source files in ~/.claude, looked up BY CONTENT
    (W-20260929-A82 item 5). R1: the sha256 decides which source is the right
    one; no name or size ever does. Built lazily, hashed once per file, and
    only ever asked by `ccw repair` for a folder it would otherwise refuse, so
    a healthy run hashes nothing here."""

    def __init__(self, claude_home: Path, session_uuid: str) -> None:
        self.claude_home = claude_home
        self.session_uuid = session_uuid
        self._by_hash: dict[str, Path] | None = None

    def _files(self) -> list[Path]:
        out: list[Path] = []
        projects = self.claude_home / "projects"
        try:
            project_dirs = [d for d in projects.iterdir() if d.is_dir()]
        except OSError:
            project_dirs = []
        for project in project_dirs:
            beside = project / self.session_uuid
            for name in (SUBAGENTS_DIR, TOOL_RESULTS_DIR, WORKFLOWS_DIR):
                root = beside / name
                if root.is_dir():
                    out.extend(q for q in root.rglob("*") if q.is_file())
        history = external.file_history_dir(self.claude_home, self.session_uuid)
        if history is not None:
            out.extend(q for q in history.rglob("*") if q.is_file())
        out.extend(external.todo_files(self.claude_home, self.session_uuid))
        return out

    def find(self, sha256: str, *, paste_name: str | None = None) -> Path | None:
        """A source file whose bytes hash to `sha256`, or None. A paste is looked
        up by its own content-addressed name in paste-cache/, then hash-checked."""
        if paste_name is not None:
            candidate = self.claude_home / PASTE_CACHE_DIR / Path(paste_name).name
            try:
                return candidate if store.sha256_hex(candidate.read_bytes()) == sha256 else None
            except OSError:
                return None
        if self._by_hash is None:
            self._by_hash = {}
            for path in self._files():
                try:
                    self._by_hash.setdefault(store.sha256_hex(path.read_bytes()), path)
                except OSError:
                    continue
        return self._by_hash.get(sha256)


def copies_match_sources(session_dir: Path, claude_home: Path, session_uuid: str) -> bool:
    """Every copied companion file and sub-agent in the folder equals a source
    file in ~/.claude byte for byte (W-20260929-A82 item 3). Used ONLY when the
    folder has no manifest: then there is no record to keep, and this is the
    one other witness that the copies are what ccw copied. A folder with no
    copies vouches for itself; a copy with no matching source does not."""
    index = _SourceIndex(claude_home, session_uuid)
    for name in COMPANION_MANIFEST_KEYS:
        for relative, path in _companion_files(session_dir, name):
            digest = store.sha256_hex(path.read_bytes())
            paste = relative if name == PASTES_DIR else None
            if index.find(digest, paste_name=paste) is None:
                return False
    for _agent_id, path in _subagent_files(session_dir):
        if index.find(store.sha256_hex(path.read_bytes())) is None:
            return False
    return True


def restore_from_sources(
    archive_root: Path, session_dir: Path, claude_home: Path, session_uuid: str
) -> list[str]:
    """Put back, byte for byte, every copied companion file or sub-agent whose
    bytes no longer match the manifest's record, when a source file in
    ~/.claude hashes to exactly that record (W-20260929-A82 item 5; ruling:
    Gavin). A RESTORE, never an accept: the record decides what is right, the
    sha256 decides which source is it (R1), and with no matching source the
    file is left alone. The changed bytes are set aside first under
    `<archive_root>/_not-sessions/displaced/<label>/<folder>/`, so nothing is
    destroyed (R4). A vanished sub-agent is not restored here (its folder name
    comes from its payload); a storing sweep re-copies it from its source.
    Returns the restored names, relative to the session folder."""
    try:
        manifest = _previous_manifest(session_dir)
    except ManifestUnreadable:
        return []
    index = _SourceIndex(claude_home, session_uuid)
    restored: list[str] = []
    wanted: list[tuple[str, Path, str, str | None]] = []
    for name, key in COMPANION_MANIFEST_KEYS.items():
        old = _old_records(manifest.get(key), "name") or {}
        for relative, rec in old.items():
            sha = rec.get("sha256")
            if isinstance(sha, str) and sha:
                paste = relative if name == PASTES_DIR else None
                wanted.append((f"{name}/{relative}", session_dir / name / relative, sha, paste))
    live_agents = dict(_subagent_files(session_dir))
    for agent_id, rec in (_old_records(manifest.get("subagents"), "agent_id") or {}).items():
        sha = rec.get("sha256")
        path = live_agents.get(agent_id)
        if isinstance(sha, str) and sha and path is not None:
            wanted.append((path.relative_to(session_dir).as_posix(), path, sha, None))
    for relative, target, sha, paste in wanted:
        try:
            current = target.read_bytes() if target.is_file() else None
        except OSError:
            continue
        if current is not None and store.sha256_hex(current) == sha:
            continue
        source = index.find(sha, paste_name=paste)
        if source is None:
            continue
        data = source.read_bytes()
        if store.sha256_hex(data) != sha:
            continue  # the source changed between the lookup and the read
        if current is not None:
            aside = (
                archive_root / NOT_SESSIONS_LABEL / DISPLACED_DIR / session_dir.parent.name
                / session_dir.name / f"{relative}.{store.sha256_hex(current)[:12]}"
            )
            make_folder(archive_root, aside.parent)
            store.write_if_absent(aside, current)
        make_below(session_dir, target.parent)
        store.atomic_write(target, data, check=True)
        restored.append(relative)
    return restored


def restore_payload(
    session_dir: Path,
    claude_home: Path,
    session_uuid: str,
    head_hash: str,
    *,
    warehouse_root: Path,
) -> str | None:
    """Mend a session file the drive damaged, from its source in ~/.claude
    (#13012). Returns the mended name, or None when nothing was done.

    `restore_from_sources` for the transcript itself, with the catalog as the
    record. It acts only when a source file hashes to exactly the catalog's head
    (R1) and the archived copy is that source with bytes turned to zero
    (`store.only_zeroed`). Any other difference stays held for a person (R5)."""
    target = sole_jsonl(session_dir)
    if target is None or store.sha256_file(target) == head_hash:
        return None
    for source in sorted((claude_home / "projects").glob(f"*/{session_uuid}*{_JSONL_SUFFIX}")):
        try:
            data = source.read_bytes()
        except OSError:
            continue
        if store.sha256_hex(data) != head_hash:
            continue
        with session_lock(warehouse_root, target.stem):
            if not store.only_zeroed(target.read_bytes(), data):
                return None
            _heal(target, data)
        return target.name
    return None


def _with_subagents(manifest_bytes: bytes, records: list[dict[str, object]]) -> bytes:
    """Record this session's sub-agents in its manifest (ticket 21e)."""
    manifest = cast(dict[str, object], json.loads(manifest_bytes.decode("utf-8")))
    manifest["subagents"] = records
    return json.dumps(manifest, sort_keys=True, indent=2).encode("utf-8") + b"\n"


def _with_prompts(manifest_bytes: bytes, directory: Path) -> bytes:
    """Record this session's `prompts.jsonl` in its manifest (ticket 39d).

    Same shape as `_with_subagents`/`_with_companions`: computed from the
    ARCHIVE FOLDER, not from `history.jsonl` itself, because a re-render long
    after the sweep's split pass wrote the file can see no source data at all -
    only what already sits in the folder.
    """
    manifest = cast(dict[str, object], json.loads(manifest_bytes.decode("utf-8")))
    manifest["prompts"] = prompts_record(directory)
    return json.dumps(manifest, sort_keys=True, indent=2).encode("utf-8") + b"\n"


def _with_custom_title(manifest_bytes: bytes, directory: Path) -> bytes:
    """Record this session's `custom-title.json` in its manifest.

    Same shape as `_with_prompts`, computed from the ARCHIVE FOLDER rather than
    the source tree for the same reason: a re-render long after the copier ran
    can see no source directory at all, only what already sits in the folder.
    """
    manifest = cast(dict[str, object], json.loads(manifest_bytes.decode("utf-8")))
    manifest["custom_title"] = custom_title_record(directory)
    return json.dumps(manifest, sort_keys=True, indent=2).encode("utf-8") + b"\n"


def _with_companions(
    manifest_bytes: bytes, directory: Path, previous: dict[str, object]
) -> bytes:
    """Record this session's copied sidecar files in its manifest (ticket 38).

    Two NEW TOP-LEVEL KEYS per DESIGN 6, never an amendment to the `loss` block:
    a file that was copied is not a file that was lost, the same distinction
    ticket 18's `unrecognised` key had to draw. Both are always present, `[]`
    when there are none, so a reader can tell "this session had none" from "this
    manifest predates the feature" (F6).

    Computed from the ARCHIVE FOLDER rather than from the source tree, exactly
    like `subagents`, because the manifest describes what the folder holds. The
    render child and `build` both re-render manifests long after the copier has
    finished and can see no source directory at all.

    A changed or vanished file keeps its PREVIOUS record (`kept_companion_records`,
    W-20260929-A82), so no re-render can record damage as the new truth.
    """
    manifest = cast(dict[str, object], json.loads(manifest_bytes.decode("utf-8")))
    for name, key in COMPANION_MANIFEST_KEYS.items():
        manifest[key] = kept_companion_records(directory, name, previous.get(key))
    return json.dumps(manifest, sort_keys=True, indent=2).encode("utf-8") + b"\n"


def _with_refusal(manifest_bytes: bytes, archived: int, offered: int, reason: str) -> bytes:
    """Record a refused replacement IN the manifest. Never silent (F6): a
    re-capture that leaves the archive unchanged must always say why - there is
    more than one reason (smaller, or same size but different content), so the
    reason is a parameter rather than a hardcoded string."""
    manifest = cast(dict[str, object], json.loads(manifest_bytes.decode("utf-8")))
    manifest["replace_refused"] = {
        "reason": reason,
        "archived_bytes": archived,
        "offered_bytes": offered,
    }
    return json.dumps(manifest, sort_keys=True, indent=2).encode("utf-8") + b"\n"


def migrate(
    warehouse_root: Path,
    archive_root: Path,
    options: render.RenderOptions,
    timezone: str,
    *,
    progress: int = 0,
    rebuild: bool = False,
    recheck_only: frozenset[str] | None = None,
) -> MigrationReport:
    """Build the archive tree from `objects/`, beside the existing warehouse.

    Reads objects and the catalog; writes only under `archive_root`. Nothing
    under `warehouse_root` is modified or removed, so the worst outcome of a
    failure at any point is a partly-built new tree beside a completely intact
    old one.

    INCREMENTAL BY DEFAULT (ticket 30): a session whose folder already matches
    its current payload, render config and renderer version is skipped before
    its stored payload is even read. `rebuild=True` is the escape hatch,
    mirroring `ccw build --rebuild` - it forces every session through the full
    read-parse-render path regardless of what is already on disk.

    `recheck_only` is `dirty_folders`' answer (#11481): a folder outside it is
    checked without re-hashing its sub-agents and side files. None, the default,
    is the full check of every folder.
    """
    report = MigrationReport()
    # R14. This was the ONLY write surface in the codebase taking no lock, while
    # build, capture, migrate, relocate and sweep all take one. The
    # replace-if-larger path stats a file and then writes it, so
    # identity-idempotence does NOT make two concurrent runs harmless, and R14's
    # own wording therefore requires a lock rather than permitting one.
    if not store.acquire_lock(warehouse_root, ARCHIVE_LOCK):
        report.lock_held = True
        return report
    try:
        return _migrate_locked(
            warehouse_root, archive_root, options, timezone, report, progress,
            rebuild=rebuild, recheck_only=recheck_only,
        )
    finally:
        store.release_lock(warehouse_root, ARCHIVE_LOCK)


def _migrate_locked(
    warehouse_root: Path,
    archive_root: Path,
    options: render.RenderOptions,
    timezone: str,
    report: MigrationReport,
    progress: int,
    *,
    rebuild: bool = False,
    recheck_only: frozenset[str] | None = None,
) -> MigrationReport:
    """The migration body, with the lock already held."""
    conn = catalog.open_catalog(warehouse_root)
    try:
        rows = _session_rows(conn)
    finally:
        conn.close()

    # ONE FOLDER, SETTLED ONCE (#11481). Every version of a session is a row, and
    # all of them name one folder. With the vault retired an old version's bytes
    # are gone, so its row could only re-check the folder from the folder's own
    # JSONL: 7,023 such rows on 25 Dec 2026, each reading a whole session twice.
    # They wait until every other row has run, then count as unchanged if their
    # folder was settled by then.
    settled: set[Path] = set()
    waiting: list[tuple[str, str, str, str | None, str | None]] = []
    total = len(rows)

    def in_order() -> "Iterator[tuple[str, str, str, str | None, str | None]]":
        yield from rows
        yield from waiting

    for index, row in enumerate(in_order(), start=1):
        hash_, label, stem, first_ts, session_uuid = row
        waited = index > total
        # Named unconditionally (cheap: a path join, no I/O) so the vault-gone
        # fallback below can find this session's own JSONL even when
        # `rebuild=True` skips the `folder_is_current` fast path.
        directory = build.archive_dir(
            archive_root, label, first_ts, session_uuid, timezone, fallback_stem=stem
        )
        if not rebuild:
            # THE BIG WIN (ticket 30): name the folder from the catalog row
            # alone, with the SAME naming call write_session_folder makes
            # (R9), and check it before store.get() is ever called - so an
            # unchanged session costs one small file read instead of a store
            # read, a parse and a five-file render. Measured on a 20,740-folder
            # real archive: 97.75% of sessions take this branch on an
            # unchanged run.
            #
            # If the catalog's first_ts/session_uuid ever disagreed with the
            # payload's own parse - narrow: 7 of 20,793 rows on this warehouse
            # have no session_uuid, 12 no first_ts - the directory computed
            # here would simply not be the real one. No manifest is found
            # there, folder_is_current returns False, and this falls through
            # to the exact path below. Safe by construction: this can only
            # ever cause an unnecessary rebuild, never a wrongful skip.
            deep = (
                recheck_only is None
                or directory.relative_to(archive_root).as_posix() in recheck_only
            )
            if not waited and folder_is_current(directory, hash_, options, deep=deep):
                settled.add(directory)
                report.skipped_current += 1
                if progress and index % progress == 0:
                    print(f"  {index}/{len(rows)} {report.summary()}", flush=True)
                continue
        if waited and directory in settled:
            report.skipped_current += 1
            continue
        try:
            # store.object_path appends `objects/` itself; passing it again was
            # the first defect here, and R10 is why it surfaced as two named
            # items rather than as a crash on the first session.
            data = store.get(warehouse_root, hash_)
        except OSError as exc:
            # The vault can be retired entirely (keep_objects=false, ticket
            # 27.4). A session that already has a real archive folder does not
            # need the vault to refresh it -- its own JSONL, already safely on
            # disk, IS the payload. Only a row with no archive folder at all
            # (never archived) genuinely has nothing left here to recover.
            existing_jsonl = directory / f"{stem}{_JSONL_SUFFIX}"
            if existing_jsonl.exists():
                if not waited:
                    waiting.append(row)
                    continue
                data = existing_jsonl.read_bytes()
            elif session_uuid is None:
                # A catalog row with no session_uuid at all cannot be a real
                # Claude Code session (is_session's own check, below, requires
                # a sessionId the parse would have recorded as this column).
                # Real population on this machine, confirmed 2026-08-24: the
                # 7 workflow-journal vault objects imported without a
                # sessionId (see CLAUDE.md's own account) - permanently
                # vault-only, already backed up outside the warehouse, and
                # with the vault retired there is genuinely nothing left to
                # read. Counting these as `failed` forever would make this
                # job's exit code permanently non-zero regardless of whether
                # anything is actually wrong - exactly the chronic-false-
                # alarm shape this project has already been burned by twice
                # (ticket 24.7's own history). `skipped_not_a_session` is the
                # existing, honest bucket for "not a session, nothing to do".
                report.skipped_not_a_session.append(hash_)
                continue
            else:
                report.failed.append((hash_, f"unreadable: {exc}"))
                continue
        if not is_session(data):
            report.skipped_not_a_session.append(hash_)
            continue
        try:
            result = write_session_folder(
                archive_root,
                label,
                data,
                options,
                timezone,
                warehouse_root=warehouse_root,
                fallback_stem=stem,
                rebuild=rebuild,
            )
        except ManifestUnreadable as exc:
            record_hold(warehouse_root, exc.directory, str(exc))
            report.held.append((hash_, str(exc)))
            continue
        except Exception as exc:  # noqa: BLE001 - R10: name it and carry on
            report.failed.append((hash_, f"{type(exc).__name__}: {exc}"))
            continue
        settled.add(directory)
        if result.skipped_current:
            report.skipped_current += 1
        else:
            report.written += 1
        if not result.wrote_projections:
            report.archived_without_projections += 1
        if result.refused_smaller:
            report.refused_smaller.append(hash_)
        if result.refused_equal_size:
            report.refused_equal_size.append(hash_)
        if progress and index % progress == 0:
            print(f"  {index}/{len(rows)} {report.summary()}", flush=True)
    return report


def _session_rows(conn: sqlite3.Connection) -> list[tuple[str, str, str, str | None, str | None]]:
    """(hash, project label, stem (`build.session_stem`), first_ts, session_uuid) for every
    session the catalog holds.

    EVERY row, not only heads: the archive keeps what it was given, and the
    supersede chain is a catalog concept that the folder name resolves anyway
    (same uuid, same start time, same folder).

    `first_ts`/`session_uuid` were added by ticket 30 so the incremental skip
    can name a session's folder straight from this row, without reading its
    stored payload first (`build._heads` already selects the same two columns
    for exactly this reason).
    """
    sql = (
        "SELECT s.hash, p.label, s.short, s.first_ts, s.session_uuid"
        " FROM session s JOIN project p ON p.id = s.project_id"
    )
    out: list[tuple[str, str, str, str | None, str | None]] = []
    for row in conn.execute(sql).fetchall():
        out.append((
            str(row[0]),
            str(row[1]),
            build.session_stem(cast(str | None, row[4]), str(row[2])),
            cast(str | None, row[3]),
            cast(str | None, row[4]),
        ))
    return out


PROJECT_JSON = "project.json"


@dataclass(frozen=True)
class Alias:
    path: str
    kind: str


@dataclass(frozen=True)
class ProjectRecord:
    label: str
    aliases: tuple[Alias, ...]


def write_project_files(warehouse_root: Path, archive_root: Path) -> int:
    """One `project.json` per project folder: label plus every known path.

    This is what makes the catalog a DISPOSABLE INDEX rather than a load-bearing
    database (DESIGN 15, 2026-08-02). The LABEL survives without it, because the
    label IS the parent folder name. What does not survive is `project_alias`,
    which maps the encoded dirs and cwds Claude Code used to the name the
    operator chose; lose it and the next capture splits a renamed project in
    two. Until this file exists, "the catalog can be deleted and rebuilt by a
    rescan" is a claim the product cannot honour, and an unhonoured guarantee is
    the F6 class this project exists to ban.
    """
    conn = catalog.open_catalog(warehouse_root)
    try:
        rows = conn.execute(
            "SELECT p.label, a.path, a.kind FROM project_alias a"
            " JOIN project p ON p.id = a.project_id"
            " ORDER BY p.label, a.kind, a.path"
        ).fetchall()
        labels = [str(row[0]) for row in conn.execute("SELECT label FROM project").fetchall()]
    finally:
        conn.close()

    grouped: dict[str, list[Alias]] = {label: [] for label in labels}
    for row in rows:
        grouped.setdefault(str(row[0]), []).append(Alias(str(row[1]), str(row[2])))

    return sum(
        1
        for label, aliases in grouped.items()
        if write_project_file(archive_root, label, tuple(aliases))
    )


def sidecar_bytes(label: str, aliases: Sequence[Alias]) -> bytes:
    """The one renderer of a `project.json` body (R9/F8).

    Two writers now call it, the bulk verb and the capture path, and a second
    copy of this dict would drift the first time either was touched. Sorted and
    indented so the file is diffable and so an unchanged project produces
    byte-identical output, which is what makes the skip in `write_project_file`
    possible at all.
    """
    ordered = sorted(aliases, key=lambda a: (a.kind, a.path))
    payload = {
        "label": label,
        "aliases": [{"path": a.path, "kind": a.kind} for a in ordered],
    }
    return json.dumps(payload, sort_keys=True, indent=2).encode("utf-8") + b"\n"


def write_project_file(archive_root: Path, label: str, aliases: Sequence[Alias]) -> bool:
    """One project's sidecar. Returns whether it actually wrote.

    UNCHANGED CONTENT IS NOT REWRITTEN, and that is load bearing rather than
    tidy: the capture path calls this on EVERY capture (ticket 28.21), so a
    4,756-payload import would otherwise rewrite one project's sidecar thousands
    of times and churn its mtime on every one. The skip is on CONTENT, never on
    existence, because a project that has just learned a new alias must have it
    recorded.
    """
    directory = archive_root / (build.component(label) or "_unlabeled")
    if not directory.is_dir():
        # A project with no surviving session has no folder to describe.
        return False
    return store.write_if_changed(directory / PROJECT_JSON, sidecar_bytes(label, aliases))


def project_record(conn: sqlite3.Connection, project_id: int) -> ProjectRecord | None:
    """One project's label and aliases, for the capture path's single-project
    write. The bulk verb reads every project in two queries; doing that on every
    capture would be O(all projects) per session."""
    row = conn.execute("SELECT label FROM project WHERE id = ?", (project_id,)).fetchone()
    if row is None:
        return None
    label = str(cast("tuple[object, ...]", row)[0])
    aliases = tuple(
        Alias(str(r[0]), str(r[1]))
        for r in conn.execute(
            "SELECT path, kind FROM project_alias WHERE project_id = ? ORDER BY kind, path",
            (project_id,),
        ).fetchall()
    )
    return ProjectRecord(label, aliases)


def read_projects(archive_root: Path) -> list[ProjectRecord]:
    """Every project the TREE describes, read without touching a database.

    The round trip that proves the catalog is disposable: delete it, call this,
    and the labels and aliases come back. A folder with no sidecar, or a corrupt
    one, is SKIPPED rather than fatal (R5) - a rescan that dies on the first gap
    is a rescan nobody can run on a real archive.
    """
    out: list[ProjectRecord] = []
    for label_dir in sorted(p for p in archive_root.iterdir() if p.is_dir()):
        # Reserved names are never labels, the same rule `walk_folders` applies
        # (ticket 44a: the root marker's name joined the set).
        if label_dir.name in build.RESERVED_LABELS:
            continue
        sidecar = label_dir / PROJECT_JSON
        if not sidecar.is_file():
            continue
        try:
            loaded: object = json.loads(sidecar.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(loaded, dict):
            continue
        payload = cast(dict[str, object], loaded)
        label = payload.get("label")
        raw = payload.get("aliases")
        if not isinstance(label, str) or not isinstance(raw, list):
            continue
        aliases: list[Alias] = []
        for element in cast(list[object], raw):
            if not isinstance(element, dict):
                continue
            item = cast(dict[str, object], element)
            path, kind = item.get("path"), item.get("kind")
            if isinstance(path, str) and isinstance(kind, str):
                aliases.append(Alias(path, kind))
        out.append(ProjectRecord(label, tuple(aliases)))
    return out


@dataclass(frozen=True)
class FolderProblem:
    directory: Path
    problem: str
    # The file the problem is about, when it is one file that exists
    # (W-20260929-A82): `doctor._written_after_manifest` reads it for the
    # batch-lock pending rule, so no caller re-derives a path from the text.
    path: Path | None = None
    # A sub-agent that is its record's bytes plus more (`_appended`): explained
    # by growth (A76), proved by the prefix hash, not by size.
    grew: bool = False


@dataclass(frozen=True)
class KnownPayload:
    """What the catalog already records about the payload a folder should hold,
    handed to `verify_folder` to make it the QUICK check (W-20260929-A74).

    `sizes` maps each catalog version of this session (sha256) to its
    `size_bytes`, so the main JSONL's expected length is looked up by the hash
    the folder's OWN manifest names, never assumed to be the newest row's."""

    session_uuid: str | None
    first_ts: str | None
    hidden: bool
    sizes: Mapping[str, int]


# Does the file at `path` still hold what a record says: (path, sha256, recorded
# bytes or None). The full check and the quick check differ ONLY here; every
# other rule in `verify_folder` is shared, so the two cannot drift (R9).
_Matches = Callable[[Path, str, object], bool]


def _hash_matches(path: Path, sha256: str, _size: object) -> bool:
    # In pieces: a sub-agent or side file is as large as a session (#12213).
    return store.sha256_file(path) == sha256


def _size_matches(path: Path, sha256: str, size: object) -> bool:
    """Recorded length against the file's length, one stat. A record with no
    size (written before records carried `bytes`) is hashed instead: checked the
    slow way, never skipped. R1: a size difference PROVES the bytes differ; an
    equal size proves nothing, which is the trade-off the quick check accepts
    (tests/test_doctor_quick_desync.py::
    test_a_same_size_change_passes_doctor_but_the_full_check_catches_it)."""
    if isinstance(size, int) and not isinstance(size, bool):
        # R1: the one sanctioned size equality (tests/test_fences.py
        # SIZE_EQUALITY_SANCTIONED). It screens, it never decides identity.
        return path.stat().st_size == size
    return _hash_matches(path, sha256, size)


def verify_folder(
    directory: Path, timezone: str, *, known: KnownPayload | None = None
) -> list[FolderProblem]:
    """Archive integrity for one folder (ruling (b), 2026-08-02).

    Three questions, all answerable from the folder alone with no vault and no
    catalog: does the JSONL still match the `source_hash` its manifest recorded,
    are all five generated files present, and does the folder NAME agree with
    the payload's own uuid and start time.

    TWO DEPTHS, ONE SET OF RULES (W-20260929-A74; ruling: Gavin, 2026-09-29,
    option 1). With `known` omitted this is the FULL check: every recorded file
    is read and sha256-hashed and the JSONL is parsed. `ccw repair`, `ccw archive
    --verify` and every writer's own re-check use it. With `known` given it is
    the QUICK check `ccw doctor` runs at SessionStart: presence and recorded
    size by `stat`, the hidden flag and the name from the catalog's row, and no
    file is opened except `manifest.json`
    (tests/test_doctor_quick_desync.py::
    test_doctor_desync_opens_only_manifests_and_hashes_nothing_when_healthy).
    Measured 2026-09-29 on the network share: the full check over doctor's 25
    folders read 118 MB in 557 opens and took 17 to 44 s against a 45 s hook
    budget. What the quick check cannot see, a same-size rewrite, the full
    check still detects (daily repair, weekly verify).
    """
    problems: list[FolderProblem] = []
    jsonl = _sole_jsonl(directory)
    if jsonl is None:
        return [FolderProblem(directory, "no session JSONL in the folder")]

    manifest_path = directory / _MANIFEST
    actual: str | None = None
    if known is None:
        # One read feeds the parser and the hash, a block at a time: neither the
        # payload nor its entries are ever held (#12213).
        digest = hashlib.sha256()
        meta = parse_session_blocks(store.passing(store.file_blocks(jsonl), digest.update))
        actual = digest.hexdigest()
        hidden, first_ts, session_uuid = meta.hidden, meta.first_ts, meta.session_uuid
        matches: _Matches = _hash_matches
    else:
        hidden, first_ts, session_uuid = known.hidden, known.first_ts, known.session_uuid
        matches = _size_matches

    if hidden:
        # Archived without projections by design; only the name is checkable.
        return _name_problems(directory, first_ts, session_uuid, timezone)

    for name in GENERATED_NAMES:
        if not (directory / name).exists():
            problems.append(FolderProblem(directory, f"missing {name}"))
    if manifest_path.exists():
        manifest: dict[str, object] | None = None
        try:
            manifest = cast(
                dict[str, object], json.loads(manifest_path.read_text(encoding="utf-8"))
            )
            recorded = str(manifest.get("source_hash", ""))
        except (OSError, ValueError) as exc:
            problems.append(FolderProblem(directory, f"unreadable manifest: {exc}"))
            recorded = ""
        if recorded:
            if actual is not None:
                # Hashed during the parse; reading it again from disk would
                # double the one large read on the full path.
                same = recorded == actual
            else:
                assert known is not None
                same = matches(jsonl, recorded, known.sizes.get(recorded))
            if not same:
                problems.append(
                    FolderProblem(directory, "JSONL does not match manifest source_hash", jsonl)
                )
        if manifest is not None:
            problems.extend(_subagent_problems(directory, manifest, matches))
            problems.extend(_companion_problems(directory, manifest, matches))
            problems.extend(
                _single_file_problems(directory, manifest, "prompts", PROMPTS_FILE, matches)
            )
            problems.extend(
                _single_file_problems(
                    directory, manifest, "custom_title", CUSTOM_TITLE_FILE, matches
                )
            )
    problems.extend(_name_problems(directory, first_ts, session_uuid, timezone))
    return problems


def _subagent_problems(
    directory: Path, manifest: dict[str, object], matches: _Matches
) -> list[FolderProblem]:
    """Every sub-agent the manifest lists must still be present and unaltered.

    Without this a deleted sub-agent folder is invisible to verify: five valid
    files, a matching source hash and a correct folder name all still hold.
    """
    listed = manifest.get("subagents")
    if not isinstance(listed, list):
        return []
    live = dict(_subagent_files(directory))
    out: list[FolderProblem] = []
    for raw in cast(list[object], listed):
        if not isinstance(raw, dict):
            continue
        rec = cast(dict[str, object], raw)
        agent_id = str(rec.get("agent_id", ""))
        want = str(rec.get("sha256", ""))
        if agent_id not in live:
            out.append(FolderProblem(directory, f"sub-agent {agent_id} is missing"))
        elif want and not matches(live[agent_id], want, rec.get("bytes")):
            path = live[agent_id]
            out.append(
                FolderProblem(
                    directory,
                    f"sub-agent {agent_id} does not match its hash",
                    path,
                    _appended_file(path, rec),
                )
            )
    return out


def _companion_problems(
    directory: Path, manifest: dict[str, object], matches: _Matches
) -> list[FolderProblem]:
    """Every copied sidecar file the manifest lists must still be there, unaltered.

    NO PROBLEM STRING MAY START WITH `missing `, and that is a real constraint
    rather than a style note: `doctor._desync` reclassifies a folder whose
    problems ALL start with that word as "still queued behind a render" (ticket
    34). A sidecar is never queued behind anything, so borrowing the word would
    hide a genuine loss as pending, permanently.

    A manifest with neither key yields NOTHING. Every one of the ~22,000 folders
    already in the archive is in that state until the 0.1.3 rebuild reaches it,
    and a daily `ccw repair` that alarms on all of them meanwhile is the
    crying-wolf failure `ccw doctor` exists to avoid.

    KNOWN LIMIT, stated rather than discovered later: a hidden session has no
    manifest, so its sidecars are copied but never hash-verified. That is exactly
    the position sub-agents are in today.
    """
    out: list[FolderProblem] = []
    for name, key in COMPANION_MANIFEST_KEYS.items():
        listed = manifest.get(key)
        if not isinstance(listed, list):
            continue
        noun = _COMPANION_NOUNS[name]
        live = dict(_companion_files(directory, name))
        for raw in cast(list[object], listed):
            if not isinstance(raw, dict):
                continue
            rec = cast(dict[str, object], raw)
            relative = str(rec.get("name", ""))
            want = str(rec.get("sha256", ""))
            if relative not in live:
                out.append(FolderProblem(directory, f"{noun} {relative} is missing"))
            elif want and not matches(live[relative], want, rec.get("bytes")):
                out.append(
                    FolderProblem(
                        directory, f"{noun} {relative} does not match its hash", live[relative]
                    )
                )
    return out


def _single_file_problems(
    directory: Path, manifest: dict[str, object], key: str, filename: str, matches: _Matches
) -> list[FolderProblem]:
    """A single-file record (`prompts` -> `prompts.jsonl`, ticket 39d;
    `custom_title` -> `custom-title.json`) must still match what the manifest
    recorded. One rule for both, which used to be two copies of it.

    Same "NO PROBLEM STRING MAY START WITH `missing `" constraint
    `_companion_problems` states, for the same reason (`doctor._desync`'s
    pending-render carve-out). A manifest with no such key at all yields
    NOTHING - it predates the feature, same as an old manifest with no
    companion keys.
    """
    recorded = manifest.get(key)
    if not isinstance(recorded, dict):
        return []
    recorded = cast(dict[str, object], recorded)
    path = directory / filename
    present = path.is_file()
    if recorded.get("present") and not present:
        return [FolderProblem(directory, f"{filename} is missing")]
    if recorded.get("present") and not matches(
        path, str(recorded.get("sha256")), recorded.get("bytes")
    ):
        return [FolderProblem(directory, f"{filename} does not match its hash", path)]
    if not recorded.get("present") and present:
        return [FolderProblem(directory, f"{filename} exists but the manifest says none", path)]
    return []


def _name_problems(
    directory: Path, first_ts: str | None, session_uuid: str | None, timezone: str
) -> list[FolderProblem]:
    """The folder name against the payload's start time and uuid. On the quick
    path those come from the catalog row the folder's path was computed from, so
    a folder whose name disagrees with its payload shows up there as a path that
    does not exist ("no session JSONL in the folder"), never as a pass."""
    expected = build.archive_folder_name(
        first_ts, session_uuid, timezone, fallback_stem=directory.name.split("_", 1)[-1]
    )
    if directory.name != expected:
        return [
            FolderProblem(directory, f"folder name disagrees with its payload: want {expected}")
        ]
    return []


def sole_jsonl(directory: Path) -> Path | None:
    """Public alias of the session-JSONL locator.

    `reindex` needs the SAME answer to "which file in this folder is the
    session" that `verify_folder` uses, and a second copy of the rule would be
    the F8 class: two implementations of one truth, drifting apart the first
    time either is touched. They had already drifted before this alias existed
    (2026-08-05: the reindex copy returned None for a folder holding two JSONLs
    while this one returned the first), which is the argument for the alias
    rather than an argument against needing one. Same shape as
    `build.component`.
    """
    return _sole_jsonl(directory)


def _sole_jsonl(directory: Path) -> Path | None:
    files = sorted(p for p in directory.glob(f"*{_JSONL_SUFFIX}") if p.is_file())
    return files[0] if files else None


def payload_bytes(directory: Path) -> int:
    """The most bytes of files the full `verify_folder` holds at once for this
    folder, for the pool's byte budget (ticket 46, #12213).

    The session file counts whole, as the bound on its longest line (the parser
    holds one line) and because one JSON document is held whole; the manifest is
    read whole; every other file is hashed a block at a time, so only a block
    counts. One listing and two stats; 0 when there is no JSONL, and 0 for a file
    that cannot be stat-ed, because the verify itself then reports that folder,
    and a weight never decides anything but when a read may start."""
    jsonl = _sole_jsonl(directory)
    if jsonl is None:
        return 0
    total = store.FILE_BLOCK_BYTES
    for path in (jsonl, directory / _MANIFEST):
        try:
            total += path.stat().st_size
        except OSError:
            continue
    return total


def walk_folders(archive_root: Path) -> Iterator[Path]:
    """Every session folder in the archive, in sorted order.

    `<root>/<label>/<session>/`, exactly two levels, so a stray file at either
    level is skipped rather than mistaken for a session.
    """
    for label_dir in sorted(p for p in archive_root.iterdir() if p.is_dir()):
        if label_dir.name in build.RESERVED_LABELS:
            continue
        yield from sorted(
            p
            for p in label_dir.iterdir()
            if p.is_dir() and p.name not in build.RESERVED_IN_LABEL
        )


# ---------------------------------------------------------------------------
# The archive root marker (ticket 44a)
# ---------------------------------------------------------------------------

# The file that says "this directory IS the archive root, pinned to this zone".
# Underscore-prefixed beside `_not-sessions/`, and reserved in
# `build.RESERVED_LABELS` so no walker reads it as a project label.
ROOT_MARKER = "_archive-root.json"
_MARKER_KIND = "archive_root"


class RootGone(OSError):
    """The archive root lost its marker (or vanished) at the moment a writer
    was about to make a folder in it. An OSError on purpose: every batch path
    already treats an OSError from a write as the item failing, and
    `RootGuard.run` then asks `root_problem` whether the ROOT is the cause and
    waits for it, exactly as for any other write the drop interrupts."""


# Every archive root `root_problem` has passed in THIS process. Every entry
# point that writes into the archive checks its root through it first (the
# hook and the batch verbs by `require_root`, the detached companions child
# and the custom-title copy directly, `RootGuard` per item), so in production
# this holds the root before the first folder is made. A unit test that calls
# a writer on a bare temp folder never proved one, and is not asked for a
# marker.
_PROVEN: set[Path] = set()


def make_folder(archive_root: Path, directory: Path) -> None:
    """Make `directory` and every level between it and `archive_root`, but
    only while a root this process proved still carries its marker, and never
    the root itself.

    THE FAILURE THIS CLOSES (Network_Plan close.md item 8, 28 Nov 2026).
    `RootGuard` checks the root before every writing item, so a share that
    drops BETWEEN items is caught. The item IN FLIGHT was not: every writer
    here did `mkdir(parents=True)`, so a root that vanished after the check was
    created again as a plain local folder, and a bare mount point left behind
    by the drop was written into. One stat of the marker, at the moment the
    folder is made, closes that; the root itself is never created, so a
    vanished root raises instead of coming back on the local disk.

    `directory` outside `archive_root` is a caller's bug and raises ValueError
    (F9). Read-only when the folder already exists, apart from the stat."""
    if archive_root not in _PROVEN:
        # Never proven here: a unit caller on a temp folder. The old
        # behaviour, unchanged; no production entry point reaches this.
        directory.relative_to(archive_root)
        directory.mkdir(parents=True, exist_ok=True)
        return
    marker = archive_root / ROOT_MARKER
    if not (marker.exists() or marker.is_symlink()):
        raise RootGone(2, f"archive root has no {ROOT_MARKER} marker now", str(archive_root))
    make_below(archive_root, directory)


def make_below(anchor: Path, directory: Path) -> None:
    """Make `directory` below an `anchor` that must ALREADY exist, never the
    anchor or anything above it. For writers that put files inside an existing
    session folder (sidecars, sub-agents): a session folder that vanished with
    its share is never rebuilt from below. Raises FileNotFoundError when the
    anchor is gone, ValueError when `directory` is not below it."""
    relative = directory.relative_to(anchor)
    if directory.is_dir():
        return
    if not anchor.is_dir():
        raise FileNotFoundError(2, "the folder to write into is gone", str(anchor))
    current = anchor
    for part in relative.parts:
        current = current / part
        try:
            current.mkdir()
        except FileExistsError:
            if not current.is_dir():
                raise


# ---------------------------------------------------------------------------
# Owed builds: a hook capture the archive refused still reaches it
# ---------------------------------------------------------------------------
#
# THE FAILURE THIS CLOSES (cc-warehouse-main's finding, 28 Nov 2026, checked
# at 466d2ee). Between sweeps a box's mount point is empty, so the SessionEnd
# capture stores the session in the vault and the archive refuses it. The next
# sweep finds the hash already stored and skips it, and the sweep built only
# when it stored something, so the session never reached the archive.
#
# TWO FILES, ONE WRITER EACH, in the warehouse root (local, never the share):
# the capture path writes OWED_FILE {"last": <newest refusal, ISO UTC>}; the
# sweep writes BUILT_FILE {"through": <start of a build that kept its root>}.
# A build is owed while `last` is later than `through`. Nothing is deleted
# (R4): "owed" is a comparison, never a flag that has to be removed.

OWED_FILE = "archive-owed.json"
BUILT_FILE = "archive-built.json"
_OWED_LOCK = "archive-owed"
OWED_LOCK_WAIT = 2.0


def _stamp(path: Path, key: str) -> datetime | None:
    """The time under `key` in a small JSON file; None when the file is absent.
    Raises ValueError when it is present but unreadable as one."""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    loaded: object = json.loads(raw)
    if not isinstance(loaded, dict):
        raise ValueError(f"{path.name}: not a JSON object")
    value = cast(dict[str, object], loaded).get(key)
    if not isinstance(value, str):
        raise ValueError(f"{path.name}: no {key!r}")
    return datetime.fromisoformat(value)


def mark_owed(warehouse_root: Path, at: datetime) -> None:
    """Record that an archive write was refused or failed at `at`.

    Several hook captures can record at once, and the atomic replace makes the
    last writer win, so `last` is the newer of the old and new values: a
    slower writer carrying an older time never moves it backwards. An
    unreadable old file is replaced. Best effort: never raises, because the
    hook path that calls it must not fail on bookkeeping (SPEC 2.6)."""
    try:
        warehouse_root.mkdir(parents=True, exist_ok=True)
        # Concurrent hooks: read, take the max and replace under one lock, or
        # an older time could land last. Waits at most OWED_LOCK_WAIT seconds;
        # past that it writes anyway, since a lost record costs a session and
        # an older time at worst one extra build.
        deadline = time.monotonic() + OWED_LOCK_WAIT
        locked = store.acquire_lock(warehouse_root, _OWED_LOCK)
        while not locked and time.monotonic() < deadline:
            time.sleep(0.02)
            locked = store.acquire_lock(warehouse_root, _OWED_LOCK)
        try:
            path = warehouse_root / OWED_FILE
            try:
                old = _stamp(path, "last")
            except ValueError:
                old = None
            newest = at if old is None or at > old else old
            store.atomic_write(path, (json.dumps({"last": newest.isoformat()}) + "\n").encode())
        finally:
            if locked:
                store.release_lock(warehouse_root, _OWED_LOCK)
    except Exception:  # noqa: BLE001 - best effort, like every log sink
        return


def mark_built(warehouse_root: Path, through: datetime) -> None:
    """Record a build that started at `through` and did not lose its root."""
    payload = json.dumps({"through": through.isoformat()}) + "\n"
    store.atomic_write(warehouse_root / BUILT_FILE, payload.encode())


def archive_owed(warehouse_root: Path) -> bool:
    """True when a build is owed: no good build was ever recorded, or a
    refused archive write is newer than the last one.

    NO BUILD RECORD MEANS OWED (red-team R1, 28 Nov 2026). A catalog filled
    before this record existed (codebox's sessions, stored by 0.1.4 with no
    archive_root, so no refusal was ever written) holds sessions the archive
    may lack, and nothing else would ever build them. The first sweep with an
    archive therefore builds once. Fails toward building: an unreadable record
    of either kind counts as owed, because an extra build costs time and a
    skipped one costs a session."""
    try:
        built = _stamp(warehouse_root / BUILT_FILE, "through")
        if built is None:
            return True
        last = _stamp(warehouse_root / OWED_FILE, "last")
    except (OSError, ValueError):
        return True
    return last is not None and last > built


# ---------------------------------------------------------------------------
# Dirty folders: which folders the post-sweep build must re-hash
# ---------------------------------------------------------------------------
#
# THE COST THIS CLOSES (cc-warehouse #8701, measured 29 Nov 2026). After a
# sweep that stored anything, the build ran `folder_is_current` on every head,
# and that re-read and sha256'd every sub-agent JSONL and companion file in
# every folder only to prove nothing had changed: 301 to 848 ms a folder on the
# share over Wi-Fi, 3 to 8 hours a night. Now each writer of those contents
# marks its folder, and the post-sweep build re-hashes only marked folders
# (Gavin, cc-warehouse a07bfcf0 Q1: A; DESIGN section 15, 29 Nov 2026).
#
# NOTHING IS DELETED (R4). A build records the time it STARTED; a marker counts
# while it is newer than the last recorded check minus DIRTY_MARGIN. A mark
# made while a build runs is newer than that build's start, so it survives it.
# The markers live in the archive, not the warehouse folder, so every writer
# on every machine marks the same place with no plumbing, and one folder per
# day keeps the build's read to the last few days.
#
# ANY DOUBT IS THE FULL CHECK (R5): no recorded check, an unreadable or
# malformed marker or record, or a failed mark logged since the last check.

DIRTY_DIR = "dirty-folders"
CHECKED_FILE = "archive-checked.json"
DIRTY_MARGIN = timedelta(days=1)
MARK_FAILED = "mark-failed"

# The writers that add or change what `folder_is_current`'s deep half re-hashes
# (sub-agents, companions, prompts, title). Each marks its folder when it
# wrote. Fenced by tests/test_dirty_folders.py: every public `write_*` and
# `copy_*` here is in exactly one of these two sets.
FOLDER_CONTENT_WRITERS = frozenset({
    "write_subagent",
    "write_companion_file",
    "copy_companion_dir",
    "copy_workflow_files",
    "write_prompts",
    "write_custom_title",
})
NOT_FOLDER_CONTENT_WRITERS = frozenset({
    # Not checked by the deep half, or outside any head's folder, or the
    # render itself (which is what makes a folder current).
    "write_sidecar_notice",
    "write_stranded_sidecars",
    "write_stranded_file_history",
    "write_source",
    "write_not_a_session",
    "write_history_snapshot",
    "write_session_file",
    # 2026-12-09 (record #10228): no manifest key, so nothing the deep half
    # re-hashes changes when these write.
    "write_precompact",
    "copy_model_calls",
    "copy_session_extras",
    "write_session_folder",
    "write_project_files",
    "write_project_file",
})

_MARK_FAILURES: list[str] = []


def _archive_root_of(directory: Path) -> Path | None:
    """The archive root `directory` sits in: a root proven in this process,
    else the nearest ancestor holding the root marker, else None."""
    proven = [root for root in _PROVEN if root in directory.parents]
    if proven:
        return max(proven, key=lambda root: len(root.parts))
    for ancestor in directory.parents:
        if (ancestor / ROOT_MARKER).is_file():
            return ancestor
    return None


def _marker_path(archive_root: Path, relative: str, at: datetime) -> Path:
    name = f"{store.sha256_hex(relative.encode('utf-8'))[:16]}.json"
    return archive_root / NOT_SESSIONS_LABEL / DIRTY_DIR / at.strftime("%Y-%m-%d") / name


def mark_dirty(session_dir: Path) -> None:
    """Record that `session_dir`'s contents changed since its last render.

    Never raises: the write it follows has already happened, and failing that
    item now would report a written file as lost. A failed mark is kept for
    `take_mark_failures`, which the CLI logs to capture.jsonl, and a logged
    failure makes the next post-sweep build run the full check (F7, R5)."""
    try:
        root = _archive_root_of(session_dir)
        if root is None:
            return  # not inside an archive: no build would ever read the mark
        relative = session_dir.relative_to(root).as_posix()
        at = datetime.now(UTC)
        target = _marker_path(root, relative, at)
        make_folder(root, target.parent)
        record = {"folder": relative, "at": at.isoformat()}
        store.atomic_write(target, (json.dumps(record, sort_keys=True) + "\n").encode())
    except (OSError, ValueError) as exc:
        _MARK_FAILURES.append(f"{session_dir}: {type(exc).__name__}: {exc}")


def take_mark_failures() -> list[str]:
    """The marks that failed in this process since the last call, emptied."""
    taken = list(_MARK_FAILURES)
    _MARK_FAILURES.clear()
    return taken


def mark_checked(warehouse_root: Path, through: datetime) -> None:
    """Record a post-sweep build that checked every head and started at `through`."""
    payload = json.dumps({"through": through.isoformat()}) + "\n"
    store.atomic_write(warehouse_root / CHECKED_FILE, payload.encode())


def _mark_failed_since(warehouse_root: Path, since: datetime) -> bool:
    """True when capture.jsonl logs a failed mark at or after `since`, or
    cannot be read (doubt). An absent log has logged nothing."""
    try:
        text = (warehouse_root / "logs" / "capture.jsonl").read_text(encoding="utf-8")
    except FileNotFoundError:
        return False
    except OSError:
        return True
    for line in text.splitlines():
        if MARK_FAILED not in line:
            continue
        try:
            loaded: object = json.loads(line)
            record = cast(dict[str, object], loaded)
            if record.get("status") != MARK_FAILED:
                continue
            at = datetime.fromisoformat(str(record.get("at")))
        except (ValueError, TypeError, AttributeError):
            return True
        if at >= since:
            return True
    return False


def dirty_folders(warehouse_root: Path, archive_root: Path) -> frozenset[str] | None:
    """The folders (relative to `archive_root`, POSIX form) whose contents a
    writer changed since the last recorded check, or None for "run the full
    check on every head" whenever the answer cannot be proved."""
    try:
        through = _stamp(warehouse_root / CHECKED_FILE, "through")
    except (OSError, ValueError):
        return None
    if through is None or through.tzinfo is None:
        return None
    since = through - DIRTY_MARGIN
    if _mark_failed_since(warehouse_root, since):
        return None
    base = archive_root / NOT_SESSIONS_LABEL / DIRTY_DIR
    folders: set[str] = set()
    try:
        if not base.is_dir():
            return frozenset()
        for day in sorted(base.iterdir()):
            if not day.is_dir():
                continue
            day_start = datetime.strptime(day.name, "%Y-%m-%d").replace(tzinfo=UTC)
            if day_start + timedelta(days=1) < since:
                continue
            for marker in sorted(day.iterdir()):
                if marker.suffix != ".json":
                    continue  # a temp name left by an interrupted write
                loaded: object = json.loads(marker.read_bytes())
                if not isinstance(loaded, dict):
                    return None
                record = cast(dict[str, object], loaded)
                folder = record.get("folder")
                at = datetime.fromisoformat(str(record.get("at")))
                if not isinstance(folder, str) or at.tzinfo is None:
                    return None
                if at >= since:
                    folders.add(folder)
    except (OSError, ValueError, TypeError):
        return None
    return frozenset(folders)


# The heartbeat's name at the archive root (Network_Plan close.md item 6). A
# FILE, so no walker reads it as a label (`walk_folders` lists folders only).
HEARTBEAT_REMOTE = "_heartbeat.json"


class ArchiveRootRefused(Exception):
    """A writer declined to touch `archive_root` because it cannot prove the
    directory is the archive it was configured as (ticket 44a).

    ONE named exception for every writer, so the hook, the batch verbs and the
    tests all catch the same thing rather than a family of look-alikes (R9). The
    message is `root_problem`'s own sentence, which names the path and the fix.
    """


def root_problem(archive_root: Path, zone: str, *, warehouse_root: Path | None) -> str | None:
    """Why `archive_root` is not a proven archive root for `zone`, or None.

    `warehouse_root` is REQUIRED so no caller can skip the layout check by
    omission (W-20260929-A101): an archive that overlaps the warehouse root is
    refused first, whatever its marker says (`config.layout_problem`). Only
    `init_root`, which has no warehouse in hand, passes None.

    THE FAILURE THIS CLOSES (DESIGN 15, 2026-09-28). With the archive on a
    network share, an unmounted share can leave an empty directory where the
    tree should be. Every writer did `mkdir(parents=True)`, so the hook would
    have written onto the boot disk, the catalog would have recorded it, and a
    re-mount elsewhere would have forked the archive with no signal. A marker
    at the top of the tree is the proof a bare directory cannot give.

    It also turns a zone change into a refusal. The zone is baked into every
    folder name, so a changed `archive_timezone` used to name every new session
    in a second zone beside the old ones, a hazard `config.toml` only warned
    about in prose.

    READ-ONLY AND NEVER RAISES, because `ccw doctor` calls it and doctor runs
    precisely when things are broken; any OSError becomes a sentence. It never
    creates anything either, so an absent path stays absent. `created` is
    informational and never compared: two markers written at different moments
    for the same zone are the same proof.

    Shared by `require_root` (writers) and doctor's `archive root` line (R9):
    the refusal and the diagnosis are one sentence from one function.
    """
    if warehouse_root is not None and (overlap := layout_problem(archive_root, warehouse_root)):
        return overlap
    marker = archive_root / ROOT_MARKER
    try:
        if not archive_root.is_dir():
            return (
                f"MISSING at {archive_root}: no such directory (an unmounted share"
                " looks like this); nothing was created"
            )
        if not marker.exists() and not marker.is_symlink():
            return (
                f"MISSING at {archive_root}: no {ROOT_MARKER} marker; if this IS the"
                f" archive, adopt it once with `ccw archive --to {archive_root} --init`"
            )
        raw = marker.read_text(encoding="utf-8")
    except OSError as exc:
        return f"unreadable marker {marker}: {exc}"
    try:
        loaded: object = json.loads(raw)
    except ValueError as exc:
        return f"malformed marker {marker}: {exc}"
    if not isinstance(loaded, dict):
        return f"malformed marker {marker}: not a JSON object"
    payload = cast(dict[str, object], loaded)
    if payload.get("cc_warehouse") != _MARKER_KIND:
        return f"malformed marker {marker}: not an archive_root marker"
    marked = payload.get("archive_timezone")
    if marked != zone:
        named = repr(marked) if isinstance(marked, str) else "no zone"
        return (
            f"zone mismatch at {marker}: the marker names {named}, the config says"
            f" {zone!r}; folder names are rendered in the zone, so writing here would"
            " fork the tree into two zones"
        )
    # Proven: later folders made in this process re-check the marker
    # (`make_folder`). Memory only; nothing on disk changes.
    _PROVEN.add(archive_root)
    return None


def require_root(archive_root: Path, zone: str, *, warehouse_root: Path | None) -> Path:
    """Return `archive_root` when its marker names `zone`, else raise
    `ArchiveRootRefused` (ticket 44a).

    Called ONCE at the entry of every writer that targets the archive: the
    capture path (`capture._archive_source`, and `archive_companions` for the
    detached child), `ccw sweep`, `ccw build`'s mirror, `ccw render --session`,
    `ccw archive --to`, `ccw import` and `ccw repair`. At the entry rather than
    at every `mkdir` site, so a refusal happens before the first write rather
    than partway through a batch (R10, R14). Read-only verbs never call it.
    """
    problem = root_problem(archive_root, zone, warehouse_root=warehouse_root)
    if problem is not None:
        raise ArchiveRootRefused(f"archive root refused: {problem}")
    return archive_root


def init_root(archive_root: Path, zone: str) -> bool:
    """Write the marker into `archive_root` for `zone`; True when it wrote.

    The ONE way a marker comes into being (`ccw archive --to X --init`). It
    marks an empty directory or an existing tree alike, and touches nothing but
    the marker.

    A same-zone marker already there is a no-op returning False, and nothing is
    rewritten. Any OTHER marker, a different zone, a missing zone or one that
    does not parse, is refused rather than replaced: `--init` is for adopting an
    unmarked tree, never for re-zoning a marked one, which would rename every
    folder in it.

    It creates `archive_root` itself when that is missing, but NEVER its
    parents. A missing parent is what an unmounted share looks like, and
    conjuring it into existence would recreate the exact fork the marker exists
    to prevent.
    """
    if root_problem(archive_root, zone, warehouse_root=None) is None:
        return False
    marker = archive_root / ROOT_MARKER
    if archive_root.is_dir():
        if marker.exists() or marker.is_symlink():
            raise ArchiveRootRefused(
                f"archive root refused: {root_problem(archive_root, zone, warehouse_root=None)};"
                " --init never replaces an existing marker"
            )
    elif archive_root.exists():
        raise ArchiveRootRefused(
            f"archive root refused: {archive_root} exists and is not a directory"
        )
    elif not archive_root.parent.is_dir():
        raise ArchiveRootRefused(
            f"archive root refused: {archive_root.parent} does not exist; --init"
            " creates the archive directory itself, never its parents (an unmounted"
            " share looks like this)"
        )
    else:
        archive_root.mkdir()
    payload = {
        "cc_warehouse": _MARKER_KIND,
        "archive_timezone": zone,
        "created": datetime.now(UTC).isoformat(),
    }
    data = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    if store.write_if_absent(marker, data) == "refused":
        # Another writer placed a marker between the check above and this write.
        raise ArchiveRootRefused(
            f"archive root refused: {marker} appeared while --init was running"
        )
    return True


def root_refusal(config: Config) -> BatchReport | None:
    """None when a BATCH writer may proceed; otherwise a one-item report naming
    the refusal, for `ccw sweep`, `ccw build` and `ccw import` to return before
    they take a lock or write anything (ticket 44a).

    A report rather than a raise, because those three already speak in batch
    reports: an `error` item is named on stderr, logged, and makes the verb exit
    non-zero (R10), with no new path through the CLI. One helper for all three
    so the refusal reads the same wherever it comes from (R9).
    """
    if config.archive_root is None:
        return None
    try:
        require_root(config.archive_root, config.archive_timezone, warehouse_root=config.root)
    except ArchiveRootRefused as exc:
        return BatchReport((ItemOutcome(str(config.archive_root), "error", str(exc)),))
    return None


# ---------------------------------------------------------------------------
# Waiting for a root that vanished mid-run (W-20261002-A72)
# ---------------------------------------------------------------------------

# Principal ruling 2026-10-02, "wait, then carry on": re-check every 30 s, for
# up to 15 min. Constants, not config keys: the share's measured outages were
# 1, 3, 13 and 31 minutes, and no operator has asked to tune either number.
ROOT_WAIT_POLL_SECONDS = 30.0
ROOT_WAIT_CAP_SECONDS = 15 * 60.0

# The outcome action AND the capture.jsonl status of a pause the root came back
# from; the outcome action of a run stopped because it did not.
ROOT_PAUSED = "archive-root-paused"
ROOT_LOST = "archive-root-lost"
# What a network drive that is still there answers now and then: 5 I/O error, 22 invalid
# argument, 57 socket not connected (macOS numbers). Never ccw's own finding that an
# archived copy is damaged, which carries a 5 too: another try cannot change it.
_DRIVE_HICCUP = re.compile(r"\A(?!.*ArchivedCopyDiffers).*\[Errno (?:5|22|57)\]", re.DOTALL)

# The two injection points, so a test swaps the clock instead of sleeping for
# fifteen real minutes. Read at call time, never bound as defaults.
root_wait_sleep: Callable[[float], None] = time.sleep
root_wait_clock: Callable[[], float] = time.monotonic


@dataclass(frozen=True)
class RootWait:
    """What `wait_for_root` saw: whether the root is proven at the end, how
    long it waited, and `root_problem`'s sentence (the first one when the root
    came back, the last one when it did not; None when there was no wait)."""

    returned: bool
    waited_seconds: float
    problem: str | None


def wait_for_root(archive_root: Path, zone: str, *, warehouse_root: Path | None) -> RootWait:
    """Wait while `archive_root` is not a proven root, polling every
    `ROOT_WAIT_POLL_SECONDS`, for at most `ROOT_WAIT_CAP_SECONDS`.

    A proven root returns at once, after ONE `root_problem` call and no sleep.
    "Proven" is `root_problem`'s answer and nothing else (R9): a directory
    without the marker, or with another zone's, is waited on exactly like a
    missing one, so a leftover mount point never counts as the share coming
    back (tests/test_sweep_root_pause.py::
    test_root_returns_as_a_bare_mount_point_and_nothing_is_written_into_it).
    Read-only, like `root_problem`: it never creates anything.
    """
    problem = root_problem(archive_root, zone, warehouse_root=warehouse_root)
    if problem is None:
        return RootWait(True, 0.0, None)
    first = problem
    start = root_wait_clock()
    while True:
        waited = root_wait_clock() - start
        remaining = ROOT_WAIT_CAP_SECONDS - waited
        if remaining <= 0:
            return RootWait(False, waited, problem)
        root_wait_sleep(min(ROOT_WAIT_POLL_SECONDS, remaining))
        problem = root_problem(archive_root, zone, warehouse_root=warehouse_root)
        if problem is None:
            return RootWait(True, root_wait_clock() - start, first)


class RootLost(Exception):
    """`RootGuard.run` gave up: the root did not come back within the cap.
    The guard holds the details; the batch turns them into ONE outcome."""


class RootGuard:
    """Per-item root checks for a long batch that writes into the archive.

    THE FAILURE THIS CLOSES (W-20261002-A72). `root_refusal` checks the root
    once, at entry. The 2026-10-02 02:00 sweep ran for seven hours; the share
    dropped for three minutes at 02:31 and every item after that failed, 767 of
    them. One check per writing item, in front of the write, turns a short
    outage into a pause, and also stops a write landing in an unmarked
    leftover directory at the mount path (W-20260929-A108).

    `run` is the only entry a batch needs: check before, attempt, and when the
    attempt failed AND the root is gone now, wait and retry that item once. A
    failure with the root still proven is an ordinary item failure (R10) and
    never waits. Inert when no `archive_root` is configured.

    Proved in tests/test_sweep_root_pause.py: the pause and carry on
    (test_root_vanishes_between_items_and_returns_nothing_fails), the retry
    (test_root_vanishes_during_an_item_and_that_item_is_retried_once), the one
    stop line (test_root_never_returns_stops_with_one_line), no wait on an
    ordinary failure (test_an_ordinary_item_failure_with_the_root_fine_never_waits)
    and no check without a root
    (test_no_archive_root_configured_means_no_checks_at_all).
    """

    def __init__(self, config: Config, verb: str) -> None:
        self.config = config
        self.verb = verb
        self.pauses: list[ItemOutcome] = []
        self.lost_at: datetime | None = None
        self.lost_problem: str | None = None
        self.in_flight: str | None = None

    @property
    def stopped(self) -> bool:
        return self.lost_at is not None

    def ready(self, item: str) -> bool:
        """Before a writing item: True when the root is proven, at once or
        after a pause; False when it did not come back (the batch stops)."""
        if self.config.archive_root is None:
            return True
        if self.stopped:
            return False
        return self._wait(item)

    def run[T](self, item: str, attempt: Callable[[], T], failed: Callable[[T], bool]) -> T:
        """`attempt()` for one item, guarded; raises `RootLost` to stop the batch."""
        if not self.ready(item):
            raise RootLost(item)
        outcome = attempt()
        config = self.config
        if config.archive_root is None or not failed(outcome):
            return outcome
        # The item failed. Only a root that is gone NOW makes it the root's
        # failure; with the root proven it is the item's own (R10), no wait.
        problem = root_problem(
            config.archive_root, config.archive_timezone, warehouse_root=config.root
        )
        if problem is None:
            # One more try, no wait, for the drive's own passing errors only (#1698).
            return attempt() if _DRIVE_HICCUP.search(repr(outcome)) else outcome
        if not self._wait(item):
            self.in_flight = item
            raise RootLost(item)
        return attempt()

    def _wait(self, item: str) -> bool:
        root = self.config.archive_root
        assert root is not None
        noticed = datetime.now(UTC)
        result = wait_for_root(root, self.config.archive_timezone, warehouse_root=self.config.root)
        if result.returned:
            if result.problem is not None:
                self._paused(item, result)
            return True
        self.lost_at = noticed
        self.lost_problem = result.problem
        return False

    def _paused(self, item: str, result: RootWait) -> None:
        """A pause the root came back from: one outcome for the batch's summary
        line, one record in capture.jsonl (F6, nothing silent). The message
        never starts `sweep: `, which `doctor._sweep_unfinished` reads as the
        run's own summary."""
        from cc_warehouse import notify

        waited = round(result.waited_seconds)
        detail = f"paused {waited} s before {item} ({result.problem}); it came back"
        self.pauses.append(ItemOutcome(str(self.config.archive_root), ROOT_PAUSED, detail))
        try:
            notify.append_log(
                self.config,
                {
                    "at": datetime.now(UTC).isoformat(),
                    "status": ROOT_PAUSED,
                    "session": None,
                    "project": None,
                    "message": f"{self.verb} {detail}",
                    "elapsed_ms": int(result.waited_seconds * 1000),
                },
            )
        except Exception:  # noqa: BLE001 - a log line may not fail the batch
            return

    def lost_outcome(self, left: int, unrun: Sequence[str] = ()) -> ItemOutcome:
        """The ONE outcome a stopped batch reports: when the root was lost, why,
        and how much was left undone. Shared by the sweep and its build (R9).

        `left` counts the item the guard stopped on plus every one after it in
        the same pass. When that item had already been attempted and failed as
        the root vanished, it is named instead of counted as not attempted.
        `unrun` names the later passes that never started."""
        assert self.lost_at is not None
        when = self.lost_at.astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
        minutes = round(ROOT_WAIT_CAP_SECONDS / 60)
        not_attempted = left - 1 if self.in_flight is not None else left
        detail = (
            f"archive root lost at {when}: {self.lost_problem}; waited {minutes} min and it"
            f" did not come back; {not_attempted} item(s) not looked at,"
            " unchanged ones included"
        )
        if self.in_flight is not None:
            detail += f"; {self.in_flight} failed as the root vanished"
        if unrun:
            detail += f"; not run: {', '.join(unrun)}"
        return ItemOutcome(str(self.config.archive_root), ROOT_LOST, detail)
