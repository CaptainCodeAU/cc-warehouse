"""ccw sweep: capture transcripts the hook missed and adopt orphan store objects.

Slice 5. The sweep carries ZERO capture logic of its own (R9/F8): it walks the source
tree and hands each transcript to the ONE store-and-catalog routine,
capture.capture_transcript, exactly as the hook does. A locks/sweep O_EXCL lock keeps a
sweep from racing a second sweep (R14/F3); capture's own hash-idempotence (F1/F3) makes
racing the hook harmless. Item failures are reported and the batch continues past them
(R5/R10); sources stay read-only (F9). See DESIGN sections 4 and 13.
"""

import functools
import json
import os
import re
import sqlite3
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, cast

from cc_warehouse import capture, catalog, filed, notify, parser, registry, sidecars, store
from cc_warehouse.config import Config
from cc_warehouse.reports import BatchReport, ItemOutcome

if TYPE_CHECKING:
    from cc_warehouse import archive

# DESIGN sections 4/13: one lock per sweep, O_EXCL, stale after a recorded PID dies.
_SWEEP_LOCK = "sweep"

# Duplicated from status._UUID_RE rather than imported: status.py already imports this
# module (F8/R9's usual "one implementation" would create a cycle the other way), and
# the shared truth is Claude Code's own transcript-naming convention, not a choice either
# module owns. Same pattern doctor.py uses for the lock names it cannot import either.
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

# A live lock holder is reported as a named item so the CLI end report and exit code
# name the refusal (R10); the item is the lock's path token.
_LOCK_HELD_ITEM = "locks/sweep"

# The lock-held outcome carries this DISTINCT action (not "error") so the CLI can refuse
# with a distinct line and a non-zero exit WITHOUT counting a no-op that processed zero
# items as a batch item. Public because the CLI end report keys on it (DESIGN section 4).
LOCK_HELD_ACTION = "lock-held"

# SPEC section 8: agent-* transcripts are skipped by the default sweep (the store still
# accepts them via the hook; a config opt-in to include them lands with slice 13).
_AGENT_PREFIX = "agent-"

# Claude Code transcripts and v1 store objects share this suffix (store.put default ext).
_JSONL_SUFFIX = ".jsonl"

# `subagents/model-calls/` is pruned from the walk (record #10228). From the leaf
# module, never spelled again here (R9).
_SUBAGENTS_DIR_NAME = sidecars.SUBAGENTS_DIR
_MODEL_CALLS_DIR_NAME = sidecars.MODEL_CALLS_DIR


def is_project_memory(walk_root: Path, directory: Path) -> bool:
    """True for `<walk_root>/<project-key>/memory`, a project's memory folder.

    W-20260930-A59 (Gavin's ruling 2026-10-11): nothing under it is a session, whatever
    its content. pj keeps records there, including `claude -p` stream-json captures the
    2026-09-30 sweep cataloged as sessions. Only a segment exactly `memory`, exactly one
    level below a project key, matches: a project key that is itself `memory`, a
    `memory-tools` dir, or a deeper `memory` are all still walked.

    The project key is counted from the walk root AND from the default source tree, so
    `--source <one project dir>` or `--source ~/.claude` still skips it (2026-10-11
    red-team review). A copied tree elsewhere, walked one project at a time, is not
    recognised: nothing in a bare path says it is a project key."""
    if directory.name != sidecars.MEMORY_DIR:
        return False
    candidate = Path(os.path.abspath(directory))
    for anchor in (walk_root, _default_source()):
        try:
            parts = candidate.relative_to(os.path.abspath(anchor)).parts
        except ValueError:
            continue
        if len(parts) == 2:
            return True
    return False


def _default_source() -> Path:
    """Where Claude Code writes SessionEnd transcripts (DESIGN section 4)."""
    return Path.home() / ".claude" / "projects"


def _walk_source(
    walk_root: Path,
    *,
    skip_agents: bool = True,
    limit: int | None = None,
    include_project_memory: bool = False,
    skip_workflow_files: bool = False,
) -> tuple[list[Path], list[ItemOutcome]]:
    """The jsonl transcripts under walk_root plus a NAMED error item per directory that
    could not be listed; both sorted for determinism, agent-* skipped.

    Walks with os.walk(onerror=...) rather than Path.rglob because rglob SILENTLY swallows
    a PermissionError on a subdirectory, dropping an unreadable source tree with no report
    (an F7 under-capture that still exits 0). The onerror callback turns each directory
    OSError into a reported item (its .filename is the unreadable path) so the CLI names it
    and the exit code is non-zero, while the walk continues for the readable siblings
    (R5/R10). A missing source directory yields an empty walk rather than a crash (R5).

    `limit` (ticket 28.3, `ccw sweep --limit N`) caps the TRANSCRIPT list only, taken
    after the deterministic sort so a run is reproducible; the error list is never
    truncated, since a directory ccw could not list is worth reporting regardless of how
    small a slice was asked for. It is the walk-level knob for exercising a slice of a
    large source tree, not a promise about how many end up STORED - `already_known`
    skips and window filtering still apply to whatever this returns.

    `include_project_memory` keeps a project's `memory/` folder in the walk. Only a
    PRESENCE question may ask for it (reconcile: is this transcript still on disk?);
    every capture path keeps the default skip (W-20260930-A59, W-20261011-A03).

    `skip_workflow_files` leaves out a workflow run's journal (#13052): it is no
    session, and the sidecar pass files it in its session's folder. Asked for only
    where that pass runs (`_files_workflow_files`)."""
    if not walk_root.is_dir():
        return [], []
    errors: list[ItemOutcome] = []

    def _on_error(exc: OSError) -> None:
        name = exc.filename if isinstance(exc.filename, str) else str(walk_root)
        errors.append(
            ItemOutcome(name, "error", f"unreadable source directory: {exc.strerror or exc}")
        )

    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(walk_root, onerror=_on_error):
        base = Path(dirpath)
        if not include_project_memory:
            dirnames[:] = [d for d in dirnames if not is_project_memory(walk_root, base / d)]
        if base.name == _SUBAGENTS_DIR_NAME:
            # Request-replay lines, not a sub-agent (record #10228); copied by
            # the sidecar pass. Pruned so a renamed `.jsonl` there is never one.
            dirnames[:] = [d for d in dirnames if d != _MODEL_CALLS_DIR_NAME]
        for filename in filenames:
            if not filename.endswith(_JSONL_SUFFIX):
                continue
            if skip_agents and filename.startswith(_AGENT_PREFIX):
                continue
            path = base / filename
            if not path.is_file():
                continue
            if skip_workflow_files and _is_filed_workflow_file(path):
                continue
            found.append(path)
    transcripts = sorted(found)
    if limit is not None:
        transcripts = transcripts[:limit]
    return transcripts, sorted(errors, key=lambda outcome: outcome.item)


def _files_workflow_files(config: Config) -> bool:
    """Does this config run the pass that files a workflow's journal? Without it
    the journal is captured as before: nothing else would keep it (R5)."""
    return config.archive_root is not None and config.archive_tool_results


def _is_filed_workflow_file(path: Path) -> bool:
    """A non-sub-agent `.jsonl` inside `<uuid>/subagents/workflows/<run>/`, whose
    session the sidecar pass will visit. A packed transcript (`.jsonl.zst`) is
    never visited, so a journal beside one is still captured."""
    runs = path.parent.parent
    if runs.name != sidecars.WORKFLOWS_DIR or runs.parent.name != _SUBAGENTS_DIR_NAME:
        return False
    if sidecars.subagent_child_is_known(path.name):
        return False
    session = runs.parent.parent
    return not session.with_name(f"{session.name}{_JSONL_SUFFIX}.zst").exists()


def _cataloged_hashes(root: Path) -> frozenset[str]:
    """Session hashes already in the catalog: one SELECT on the read path (R6/F5)."""
    conn = catalog.open_catalog(root)
    try:
        rows = cast(
            list[tuple[object, ...]],
            conn.execute("SELECT hash FROM session").fetchall(),
        )
    finally:
        conn.close()
    return frozenset(cast(str, row[0]) for row in rows)


def _multi_version_heads(config: Config) -> dict[str, tuple[str, str, str | None, str]]:
    """head hash -> (session_uuid, label, first_ts, short) for every session whose catalog
    holds TWO OR MORE versions (W-20260929-A104; ruling: Gavin, option C).

    Only those can have lost a same-session capture race, so only those are worth
    one stat on the share per sweep (185 of 31,161 sessions on 2026-09-29).
    Ranked by the one head rule (`build.head_rank_cte`, R9).
    """
    from cc_warehouse import build

    conn = catalog.open_catalog(config.root)
    try:
        rows = cast(
            list[tuple[str, str, str, str | None, str]],
            conn.execute(
                build.head_rank_cte(config)
                + "SELECT hash, session_uuid, label, first_ts, short FROM ranked WHERE rn = 1"
                " AND session_uuid IN (SELECT session_uuid FROM session"
                " WHERE session_uuid IS NOT NULL GROUP BY session_uuid HAVING COUNT(*) >= 2)"
            ).fetchall(),
        )
    finally:
        conn.close()
    return {row[0]: (row[1], row[2], row[3], row[4]) for row in rows}


def _repair_head_jsonl(
    config: Config, path: Path, head: tuple[str, str, str | None, str]
) -> ItemOutcome | None:
    """Put a multi-version session's head payload back when its archive JSONL is
    SHORTER than the source that hashes to that head (W-20260929-A104).

    A capture race could leave the older payload in the archive; the pre-filter
    then skips the source forever because its hash is cataloged, and with the
    vault retired nothing else can put the head back. This re-applies
    `archive.write_source`, which decides replace-if-larger under the same
    per-session lock every writer takes. Size answers "which of two payloads
    known to differ is larger" (R1 as amended), never sameness. A MISSING JSONL
    or folder is left alone: whether a deleted folder should self-heal from its
    source is an open ruling (ticket 45), not this repair's to decide.
    """
    from cc_warehouse import archive, build

    if config.archive_root is None:
        return None
    session_uuid, label, first_ts, short = head
    # One stem rule for every writer and reader (build.session_stem,
    # W-20261001-A56). The query above only returns uuid-bearing heads, so the
    # `session-<short>` arm is unreachable here today; spelling the uuid in by
    # hand was still a second derivation of the same name.
    stem = build.session_stem(session_uuid, short)
    jsonl = (
        build.archive_dir(
            config.archive_root,
            label,
            first_ts,
            session_uuid,
            config.archive_timezone,
            fallback_stem=stem,
        )
        / f"{stem}.jsonl"
    )
    try:
        data = path.read_bytes()
        # R1 as amended: size orders two payloads known to differ (this source
        # hashes to the head); it never decides that two payloads are the same.
        if not jsonl.is_file() or jsonl.stat().st_size >= len(data):
            return None
        archive.write_source(
            config.archive_root,
            label,
            data,
            config.archive_timezone,
            warehouse_root=config.root,
            fallback_stem=stem,
        )
    except Exception as exc:  # noqa: BLE001 - R10: name it and carry on
        return ItemOutcome(path.name, "error", f"repair: {type(exc).__name__}: {exc}")
    return ItemOutcome(path.name, REPAIRED_JSONL, str(jsonl))


def _all_heads(config: Config) -> dict[str, tuple[str | None, str, str | None, str]]:
    """head hash -> (session_uuid, label, first_ts, short) for EVERY head,
    hidden ones included (the hook archives hidden sessions too). Read only
    when a build is owed (`archive.archive_owed`), so a normal night pays
    nothing for it. Ranked by the one head rule (`build.head_rank_cte`, R9)."""
    from cc_warehouse import build

    conn = catalog.open_catalog(config.root)
    try:
        rows = cast(
            list[tuple[str, str | None, str, str | None, str]],
            conn.execute(
                build.head_rank_cte(config)
                + "SELECT hash, session_uuid, label, first_ts, short FROM ranked WHERE rn = 1"
            ).fetchall(),
        )
    finally:
        conn.close()
    return {row[0]: (row[1], row[2], row[3], row[4]) for row in rows}


# The outcome of `_file_owed_head`: a head's JSONL written into a folder the
# archive lacked. Not in SIDECAR_ARCHIVED_ACTIONS: an owed build runs anyway.
FILED_OWED = "filed-owed"


def _owed_head_dir(config: Config, head: tuple[str | None, str, str | None, str]) -> Path:
    from cc_warehouse import build

    assert config.archive_root is not None
    session_uuid, label, first_ts, short = head
    return build.archive_dir(
        config.archive_root,
        label,
        first_ts,
        session_uuid,
        config.archive_timezone,
        fallback_stem=build.session_stem(session_uuid, short),
    )


def _file_owed_head(
    config: Config, path: Path, head: tuple[str | None, str, str | None, str]
) -> ItemOutcome | None:
    """Write a head's JSONL into its archive folder when the folder is missing,
    from the source file that hashes to that head (red-team R7, 28 Nov 2026).

    WHY IN THE SESSION PASS. A session the hook kept in the vault (the archive
    refused it) has no folder yet. The sub-agent pass runs next and files a
    sub-agent whose parent folder is missing under `_orphaned-subagents/`,
    where it stays (nothing deletes). Filing the parent here, before that
    pass, puts its sub-agents where they belong; the owed build then renders
    the folder. Same writer as the hook (`archive.write_source`), so the same
    per-session lock and replace-if-larger rule apply."""
    from cc_warehouse import archive, build

    assert config.archive_root is not None
    session_uuid, label, _first_ts, short = head
    try:
        written = archive.write_source(
            config.archive_root,
            label,
            path.read_bytes(),
            config.archive_timezone,
            warehouse_root=config.root,
            fallback_stem=build.session_stem(session_uuid, short),
        )
    except Exception as exc:  # noqa: BLE001 - R10: name it and carry on
        return ItemOutcome(path.name, "error", f"owed: {type(exc).__name__}: {exc}")
    return ItemOutcome(path.name, FILED_OWED, str(written))


def _orphan_object_paths(root: Path, cataloged: frozenset[str]) -> list[Path]:
    """Store objects whose content hash is not yet cataloged (DESIGN section 13).

    Object addresses are content-named (objects/<hh>/<sha256>.jsonl), so each object's
    hash is read from its path and cross-checked against `cataloged` without opening the
    object; only the orphans are handed to capture_transcript, which reads and re-adopts
    them (safe and idempotent because the hash names the object, F1/F3)."""
    objects = root / "objects"
    if not objects.is_dir():
        return []
    orphans: list[Path] = []
    for path in sorted(objects.rglob("*")):
        if not path.is_file():
            continue
        digest = path.name.split(".", 1)[0]
        if not store.is_sha256_hex(digest):
            continue
        if path.parent.parent != objects or path.parent.name != digest[:2]:
            continue
        if digest in cataloged:
            continue
        orphans.append(path)
    return orphans


def _elapsed_ms(start: float) -> int:
    return max(0, int((time.monotonic() - start) * 1000))


def _content_hash(path: Path) -> str | None:
    """The candidate's sha256, or None on an unreadable file.

    None is treated as "unknown", never as "already known" (ticket 31.3): a
    read failure here still falls through to the ordinary path, which reports
    it as an `error` item with a real message (R5/R10) rather than silently
    dropping it as a false skip."""
    try:
        return store.sha256_hex(path.read_bytes())
    except OSError:
        return None


def _record_sweep_unchanged(root: Path, count: int, elapsed_ms: int) -> None:
    """One aggregate `capture_event` row for a whole run's worth of
    already-known items, replacing the ~16,400/day one-row-per-item cost
    measured 2026-08-20 (ticket 31.3). `action` is deliberately NOT
    `skipped_unchanged` - that name means "this one payload was unchanged";
    this row names none, so `session_hash` is NULL and it gets its own
    action string, never miscountable as one session's own event (R10/F6).
    Keeps `ccw doctor`'s `fired` check (MAX(at) FROM capture_event) moving on
    a day nothing new is stored."""
    conn = catalog.open_catalog(root)
    try:
        now_iso = datetime.now(UTC).isoformat()
        catalog.record_event(
            conn, None, "sweep-unchanged", elapsed_ms, f"{count} unchanged", now_iso
        )
    finally:
        conn.close()


def _is_subagent_file(path: Path) -> bool:
    """Cheap pre-read check used only for ORDERING, never for identity.

    Identity is decided from content by archive.is_subagent (F4). This just
    decides which pass a file goes in, and being wrong here costs a pass, not a
    misfiling: the second pass re-checks properly and falls back.
    """
    from cc_warehouse import archive

    try:
        return archive.is_subagent(path.read_bytes())
    except OSError:
        return False


def _project_dir_of_subagent(path: Path) -> Path:
    """The project directory a sub-agent transcript belongs to.

    Walks UP to the `subagents/` directory rather than counting a fixed number of
    levels, because Claude Code writes two depths: `subagents/agent-*.jsonl` and
    `subagents/workflows/wf_<id>/agent-*.jsonl`. The fixed count was right for the
    first and wrong for the second, and the second is 211 real transcripts.
    """
    from cc_warehouse import archive

    for ancestor in path.parents:
        if ancestor.name == archive.SUBAGENTS_DIR:
            return ancestor.parent.parent
    return path.parent.parent.parent


def _archive_subagent(
    config: Config, path: Path, note: filed.FiledSubagents | None = None
) -> ItemOutcome | None:
    """A sub-agent transcript goes to its session's folder, not to the store.

    Sub-agents are NOT sessions (ticket 21a): they carry their PARENT'S
    sessionId, so the ordinary capture path would file one under the parent's
    name and let replace-if-larger overwrite the parent's transcript. They also
    get no catalog row - the catalog indexes sessions, and a sub-agent is part
    of one rather than one of its own.

    Returns None when this is not a sub-agent, so the caller falls through to
    the ordinary path.
    """
    from cc_warehouse import archive, build

    try:
        data = path.read_bytes()
        meta_path = path.parent / f"{path.stem}.meta.json"
        meta = meta_path.read_bytes() if meta_path.is_file() else None
    except OSError as exc:
        if _packed_away(path):
            return ItemOutcome(path.name, PACKED, "")
        return ItemOutcome(path.name, "error", f"unreadable: {exc}")
    companions = capture.subagent_companions(path)
    key = filed.key_of(data, meta, companions)
    if note is not None and (held := note.holds(key)) is not None:
        return ItemOutcome(path.name, "skipped_unchanged", str(held))
    if not archive.is_subagent(data):
        return None
    if config.archive_root is None:
        return ItemOutcome(path.name, "skipped", "sub-agent, but no archive_root is set")
    # The project dir is two levels above `subagents/`; deriving from the
    # sub-agent's own parent would produce a label made of the session uuid.
    #
    # FOUND BY `subagents/` ITSELF (ticket 38): a Workflow-tool sub-agent sits at
    # `subagents/workflows/wf_<id>/agent-*.jsonl`, two levels deeper, so a fixed
    # `parent.parent.parent` computed a label from `wf_<id>` for 211 of them. The
    # catalog lookup below usually rescued it; that is a net, not a plan.
    project_dir = _project_dir_of_subagent(path)
    label = registry.derive_label(str(project_dir))
    try:
        conn = catalog.open_catalog(config.root)
        try:
            parent = archive.parent_uuid_of(data)
            row = conn.execute(
                # The head's label: a session that changed project has a row under
                # each, and any other one files this in a folder it left (#13256).
                build.head_rank_cte(config, one_session=True)
                + "SELECT label FROM ranked WHERE rn = 1",
                (parent,),
            ).fetchone()
        finally:
            conn.close()
        if row:
            label = str(row[0])
        result = archive.write_subagent(
            config.archive_root,
            label,
            data,
            config.archive_timezone,
            meta=meta,
            companions=companions,
            render_options=(
                build.render_options(config) if config.render_subagent_projections else None
            ),
        )
    except Exception as exc:  # noqa: BLE001 - R10: name it and carry on
        return ItemOutcome(path.name, "error", f"{type(exc).__name__}: {exc}")
    if note is not None:
        # Only what the archive now holds byte for byte, in its session's own
        # folder. An orphan stays out, so it is offered again once its session
        # arrives; a refused one stays out, so every sweep still reports it (F6).
        if result.refused or result.orphaned:
            note.forget(key)
        else:
            note.add(key, result.jsonl, len(data))
    if result.unchanged:
        # Ticket 37: an unchanged one must read as unchanged, not as archived (F6).
        return ItemOutcome(path.name, "skipped_unchanged", str(result.directory))
    if result.refused:
        # Sub-agents have no manifest.json to record a refusal in, so the
        # sweep report is the only place it can be seen (F6).
        why = "smaller than archived" if result.refused_smaller else "same size, different bytes"
        return ItemOutcome(path.name, "refused-subagent", f"{why}: {result.directory}")
    action = "archived-subagent-orphaned" if result.orphaned else "archived-subagent"
    return ItemOutcome(path.name, action, str(result.directory))


# The outcomes that mean "the archive grew, even though nothing was stored".
# `cli.py` reads this to decide whether the post-sweep build has to run: a
# back-fill stores 0 sessions, and without it the manifest would never list the
# files that were just copied.
#
# INVARIANT (found in red-team review): this set must stay a SUPERSET of every
# sweep action that writes a file into an already-existing, already-rendered
# session folder's manifest-tracked contents. A future action that does this
# and forgets to list itself here would silently reopen, for one extra sweep
# cycle, the same-run manifest-staleness window this set exists to close
# - and nothing currently fences that omission, so a new action name added
# below this comment without also being added to the set is easy to miss.
# The outcome of `_repair_head_jsonl` (W-20260929-A104). Public: listed below.
REPAIRED_JSONL = "repaired-archive-jsonl"

SIDECAR_ARCHIVED_ACTIONS = frozenset({
    "archived-sidecars",
    "archived-stranded-sidecars",
    "archived-stranded-file-history",
    "archived-prompts",
    "archived-pastes",
    # W-20260929-A104: a head's JSONL put back; its folder may need re-rendering.
    REPAIRED_JSONL,
})


def project_dirs(walk_root: Path) -> list[Path]:
    """The project directories a walk of `walk_root` covers.

    Derived from the ROOT rather than from `{p.parent for p in transcripts}`,
    which is the tempting shortcut and is wrong for exactly the case the stranded
    pass exists for: a project dir holding sidecar dirs and no transcript at all
    contributes no parent to that set, so it would be invisible to the one pass
    that was supposed to find it.

    READ AT THE ROOT'S REAL LEVEL (W-20261011-A01). Inside or above the default
    source tree the projects level is known: `--source ~/.claude` covers every
    project, `--source <one project dir>` covers that one, and a root deeper than a
    project dir covers none whole. Taking the root's children as projects there
    planned a project's own `memory/WORK` as a stranded sidecar. Anywhere else (a
    copied tree) nothing says which level is which, so the root is the projects
    level, as before. `ccw status` reads this same helper (R9).
    """
    default = Path(os.path.abspath(_default_source()))
    root = Path(os.path.abspath(walk_root))
    if root == default or default.is_relative_to(root):
        listed = default
    elif root.is_relative_to(default):
        return [walk_root] if len(root.relative_to(default).parts) == 1 else []
    else:
        listed = walk_root
    try:
        return sorted(p for p in listed.iterdir() if p.is_dir())
    except OSError:
        return []


def _sidecar_dir_names(project_dir: Path) -> frozenset[str]:
    """The names of the `<uuid>/` dirs in one project dir, listed once.

    THE CHEAP PRE-FILTER for pass three, and it has to be cheap: the pass runs
    for every one of ~24,000 source transcripts on a daily sweep, and only ~1,196
    of them have a sidecar dir at all. Reading and parsing every transcript to ask
    "what is your session uuid" would be 4.2 GB of I/O to answer a question a
    single scandir per project dir answers for free.

    A NAME MATCH IS A FILTER, NEVER AN IDENTITY (F4, and ruling (c) says so in as
    many words). A hit here only means "open this one file"; what actually decides
    where a sidecar lands is the uuid parsed from the transcript's own content.
    """
    try:
        return frozenset(p.name for p in project_dir.iterdir() if p.is_dir())
    except OSError:
        return frozenset()


def _sidecar_candidate(path: Path, names: frozenset[str], keyed: frozenset[str]) -> bool:
    """Whether this transcript is worth opening for the companion pass.

    Two spellings of the local name, because Claude Code writes both:
    `<uuid>.jsonl` gives the stem, and `<uuid>.orphaned-<n>-<hash>.jsonl` (one
    exists live) gives the first dot-separated component. `keyed` adds the session
    ids that the SESSION-KEYED stores hold, so a session with file-history but no
    sidecar directory at all is still opened (ticket 39, 39b).

    All three are FILTERS on a source layout deciding which files are worth
    reading, never identity (F4). What a candidate actually is gets decided from
    its content a few lines later.
    """
    stem = path.stem
    head = path.name.split(".", 1)[0]
    return stem in names or head in names or stem in keyed or head in keyed


def _archived_session_folders(archive_root: Path) -> dict[str, Path]:
    """Every archived session's uuid mapped to its folder.

    One two-level listing, the same shape `doctor._overdue` already pays for. It
    exists for the stranded pass: "no transcript BESIDE this dir" is NOT the same
    question as "no transcript anywhere", and 4 of the 39 real stranded dirs have
    a session folder in the archive already. Filing those under `_not-sessions/`
    would put a known session's data in the drawer reserved for unknowns.
    """
    from cc_warehouse import build

    out: dict[str, Path] = {}
    try:
        label_dirs = sorted(p for p in archive_root.iterdir() if p.is_dir())
    except OSError:
        return out
    for label_dir in label_dirs:
        if label_dir.name in build.RESERVED_LABELS:
            continue
        try:
            folders = sorted(p for p in label_dir.iterdir() if p.is_dir())
        except OSError:  # noqa: PERF203 - one unreadable label never costs the rest
            continue
        for folder in folders:
            if folder.name in build.RESERVED_IN_LABEL:
                continue
            _stamp, _sep, tail = folder.name.partition("_")
            if tail:
                out.setdefault(tail, folder)
    return out


def _log_item_failure(config: Config, path: Path, detail: str) -> None:
    """Best-effort diagnostic line for a sweep item that failed capture, reviewable
    later next to the hook path's own stage-failure lines (notify.append_log,
    DESIGN R2's sanctioned exception; the SAME log, `logs/capture.jsonl`, not a new
    write path -- see capture.py's `_log_stage_failure`, the twin this mirrors).

    `detail` covers both of `_capture_item`'s two failure shapes: a raised exception's
    `f"{type}: {msg}"`, or (ticket 42 #3) `capture_transcript`'s own GRACEFUL `error`
    result's `.detail` -- an unreadable transcript, a stuck lock. Before ticket 42 #3
    only the raised-exception shape reached this log at all: the identical failure via
    the live hook was already logged (`cli._report_capture`'s error branch), so a
    sweep-discovered loss and a hook-discovered loss disagreed about whether
    `capture.jsonl` (and therefore `reconcile.find_unrecoverable`, which reads exactly
    this log) could ever see it.

    Ticket 42 #5: `path.stem` is the transcript's own filename-derived identity, a real
    session UUID for `<uuid>.jsonl` and unusable for anything else (e.g. an
    `<uuid>.orphaned-<n>-<hash>.jsonl` rename, or a sub-agent's `agent-<id>.jsonl`) -- a
    filter on WHERE to look, never an identity by itself (F4), so it is recorded as a
    structured field only when it actually parses as a UUID, never guessed at."""
    stem = path.stem
    session_uuid = stem if _UUID_RE.fullmatch(stem) else None
    try:
        record: dict[str, object] = {
            "at": datetime.now(UTC).isoformat(),
            "status": "error",
            "session": None,
            "project": None,
            "message": f"sweep item {path.name} failed: {detail}",
            "elapsed_ms": None,
        }
        if session_uuid is not None:
            record["session_uuid"] = session_uuid
        notify.append_log(config, record)
    except Exception:
        return


def _capture_item(config: Config, path: Path, guard: "archive.RootGuard") -> ItemOutcome:
    """Hand one path to the shared capture routine (R9) and record its outcome.

    capture_transcript itself only guarantees a graceful `error` result for one
    case (an unreadable file) -- its own docstring says any DEEPER failure (e.g.
    transient catalog lock contention that exhausts its retry budget) propagates
    to the caller's never-raise boundary. The hook path (`_run_hook`) has one;
    this loop did not (ticket 31.4's other flagged gap, 2026-08-24): one such
    failure used to abort the ENTIRE sweep batch mid-run, silently, with every
    session still queued simply never attempted. Wrapping it here, matching
    `_archive_subagent`'s own error handling a few lines above, closes that: name
    the item, log it for later review, and let the batch continue (R5/R10/F6).

    Ticket 42 #3: the GRACEFUL `error` return (never raised, see
    `capture_transcript`'s own docstring) used to reach only stderr via the caller's
    `ItemOutcome`, invisible to `capture.jsonl` and therefore to
    `reconcile.find_unrecoverable`. Logged here too, same writer as the raised-exception
    case just above.

    W-20261002-A72: the attempt runs under the root guard, and the failure is
    logged only once the guard has decided it stands. An attempt that failed
    because the archive root vanished under it, and then succeeded on the
    retry, must not sit in `capture.jsonl` as a lost session for
    `reconcile.find_unrecoverable` to report."""
    outcome = guard.run(path.name, functools.partial(_capture_attempt, config, path), _is_error)
    if outcome.action == "error":
        _log_item_failure(config, path, outcome.detail)
    return outcome


# A transcript packed to `<name>.jsonl.zst` between this run's listing and its turn.
PACKED = "skipped-packed"


def _packed_away(path: Path) -> bool:
    """Was this listed file packed while the run was on its way to it? The packer
    proves the archive holds the bytes first (`ccw holds`, #11586), so this is
    neither a loss nor a failure: 1,030 such items failed one run on 25 Dec 2026.
    A file that is gone with no packed copy beside it stays an error (R5)."""
    return not path.exists() and path.with_name(f"{path.name}.zst").is_file()


def _capture_attempt(config: Config, path: Path) -> ItemOutcome:
    """One call into the shared capture routine, any raise turned into an
    `error` outcome (R10). Logs nothing; `_capture_item` does, once."""
    try:
        result = capture.capture_transcript(config, path, session_id=None, cwd=None)
    except Exception as exc:  # noqa: BLE001 - R10: name it and carry on
        return ItemOutcome(path.name, "error", f"{type(exc).__name__}: {exc}")
    return ItemOutcome(path.name, result.action, result.detail)


def _is_error(outcome: ItemOutcome | None) -> bool:
    """The root guard's failure test for an item that reports an outcome."""
    return outcome is not None and outcome.action == "error"


def _subagent_attempt(
    config: Config, path: Path, note: filed.FiledSubagents | None
) -> tuple[ItemOutcome, bool]:
    """A deferred item: the sub-agent writer, or the ordinary capture when the
    payload turns out not to be a sub-agent. The flag says which ran, because
    only the capture path's failures have ever been logged (ticket 42 #3)."""
    handled = _archive_subagent(config, path, note)
    if handled is not None:
        return handled, False
    return _capture_attempt(config, path), True


def _archive_sidecars(config: Config, path: Path) -> ItemOutcome | None:
    """Pass three for ONE transcript: mirror its sidecar dirs into its folder.

    Returns None when there is nothing to do, so the caller records nothing rather
    than filling a 24,000-item report with no-ops.

    THE LABEL COMES FROM THE CATALOG, not from the sidecar's own path. A stranded
    dir's transcript can live under a DIFFERENT project dir than the sidecar (2 do
    in the live tree), and deriving a label from where the files sit would compute
    an archive folder that does not exist. When no folder is found the files are
    LEFT WHERE THEY ARE and reported, never given an invented home (R5, F4).
    """
    if config.archive_root is None or not config.archive_tool_results:
        return None
    try:
        data = path.read_bytes()
    except OSError as exc:
        if _packed_away(path):
            return None
        return ItemOutcome(path.name, "error", f"unreadable: {exc}")
    return _sidecars_of(config, path, parser.parse_session(data).session_uuid)[0]


def _sidecars_of(
    config: Config, path: Path, session_uuid: str | None
) -> tuple[ItemOutcome | None, list[Path]]:
    """`_archive_sidecars` once the session is known: its outcome, and the archive
    folders it looked in. `path` only says where the side folder is, so it may name
    a transcript that has been packed."""
    from cc_warehouse import archive, sidecars

    assert config.archive_root is not None
    directory = sidecars.locate(path, session_uuid)
    wanted = sorted(sidecars.SESSION_SIDECARS - {archive.SUBAGENTS_DIR})
    present = [name for name in wanted if (directory / name).is_dir()] if directory else []
    scan = sidecars.scan(path, session_uuid)
    # NO EARLY RETURN when there is nothing to copy and no anomaly, and the
    # missing one was a real bug: a session whose anomaly has been FIXED has
    # nothing to copy and nothing to flag, and skipping it here left its
    # `sidecars.json` claiming the anomaly forever. `write_sidecar_notice` is the
    # one that decides whether to write, and it already knows to leave a clean
    # session with no notice at all.
    # EVERY LABEL the catalog files this session under, not the first one
    # (record #10228). A session resumed from a second project dir is captured
    # under both labels and has a folder under each; `LIMIT 1` refreshed one of
    # them and left the other with stale copies and a stale notice forever.
    labels = [registry.derive_label(str(path.parent))]
    try:
        conn = catalog.open_catalog(config.root)
        try:
            rows = conn.execute(
                "SELECT DISTINCT p.label FROM session s JOIN project p ON p.id = s.project_id"
                " WHERE s.session_uuid = ? ORDER BY p.label",
                (session_uuid,),
            ).fetchall()
        finally:
            conn.close()
        if rows:
            labels = [str(row[0]) for row in rows]
        folders: list[Path] = []
        for label in labels:
            folder = archive.session_folder(
                config.archive_root, label, session_uuid, config.archive_timezone
            )
            if folder is not None and folder not in folders:
                folders.append(folder)
        if not folders:
            # Reported only when there was something to do. A session with an
            # empty sidecar dir and no archive folder is not a problem worth a
            # line in a 24,000-item report.
            if not present and not scan.has_anomaly:
                return None, []
            found = str(directory or path)
            return ItemOutcome(path.name, "skipped-sidecars-no-parent", found), []
    except Exception as exc:  # noqa: BLE001 - R10: name it and carry on
        return ItemOutcome(path.name, "error", f"{type(exc).__name__}: {exc}"), []
    written = 0
    refused: list[str] = []
    changed = False
    failed: list[str] = []
    for folder in folders:
        # One try PER FOLDER (R10): a failure in a session's second label
        # folder must not hide what was written into its first.
        try:
            one_written, one_refused, one_changed = _sidecars_into(
                config, folder, path, session_uuid, directory, present, scan
            )
        except Exception as exc:  # noqa: BLE001 - R10: name it and carry on
            failed.append(f"{folder.name}: {type(exc).__name__}: {exc}")
            continue
        written += one_written
        refused.extend(item for item in one_refused if item not in refused)
        changed = changed or one_changed
    if failed and not written:
        return ItemOutcome(path.name, "error", "; ".join(failed)), folders

    if changed:
        _log_sidecar_anomaly(config, session_uuid, path, scan, refused)
    if refused:
        return ItemOutcome(path.name, "refused-sidecar", ", ".join(refused)), folders
    if written:
        where = ", ".join(str(folder) for folder in folders)
        return ItemOutcome(path.name, "archived-sidecars", f"{written} file(s) -> {where}"), folders
    if scan.has_anomaly:
        return ItemOutcome(path.name, "sidecar-anomaly", ", ".join(scan.unknown)), folders
    return None, folders


def _archive_packed_sidecars(
    config: Config, walk_root: Path, guard: "archive.RootGuard", progress: "_Progress"
) -> list[ItemOutcome]:
    if config.archive_root is None or not config.archive_tool_results:
        return []
    note = filed.FiledSubagents(config.root, config.archive_root, PACKED_SIDECARS_FILE)
    outcomes: list[ItemOutcome] = []
    packed = _packed_sessions(walk_root)
    try:
        for index, path in enumerate(packed):
            progress.at("sidecars", len(packed), index)
            handled = guard.run(
                path.name, functools.partial(_packed_sidecars, config, path, note), _is_error
            )
            if handled is not None:
                outcomes.append(handled)
    finally:
        _save_note(note)
    return outcomes


PACKED_SIDECARS_FILE = "packed-side-files-filed.json"


def _packed_sessions(walk_root: Path) -> list[Path]:
    """Each packed session with side files, as the path its transcript had.

    Packing takes only the transcript: its side folder and file-history stay, and a
    file that arrived or changed after the last visit was never copied (#13002)."""
    out: list[Path] = []
    keyed = _session_keyed_ids(walk_root)
    for project_dir in project_dirs(walk_root):
        names = _sidecar_dir_names(project_dir)
        for packed in sorted(project_dir.glob(f"*{_JSONL_SUFFIX}.zst")):
            path = packed.with_suffix("")
            if _sidecar_candidate(path, names, keyed) and not path.exists():
                out.append(path)
    return out


def _side_files_key(path: Path, session_uuid: str) -> str | None:
    """One hash over the bytes of every side file of a packed session (R1), or None
    when it has none. Sub-agent files are left out: their own pass files them."""
    from cc_warehouse import external

    home = external.home_for_transcript(path)
    directory = sidecars.locate(path, session_uuid)
    roots = [d for d in (directory, external.file_history_dir(home, session_uuid)) if d]
    files = [
        (f"{index}/{found.relative_to(root).as_posix()}", found)
        for index, root in enumerate(roots)
        for found in sorted(root.rglob("*"))
        if found.is_file()
        and not (
            _SUBAGENTS_DIR_NAME in found.relative_to(root).parts
            and sidecars.subagent_child_is_known(found.name)
        )
    ]
    files += [(f"todo/{todo.name}", todo) for todo in external.todo_files(home, session_uuid)]
    if not files:
        return None
    lines = [f"{name} {store.sha256_hex(found.read_bytes())}" for name, found in files]
    return store.sha256_hex("\n".join([session_uuid, *lines]).encode())


def _packed_sidecars(
    config: Config, path: Path, note: filed.FiledSubagents
) -> ItemOutcome | None:
    """The sidecar pass for one packed session. The uuid is the file's name, because
    the payload cannot be read here; it only JOINS a session the catalog already
    holds (F4). The note keeps this to a local read on most nights (`filed.py`)."""
    session_uuid = path.name.split(".", 1)[0]
    try:
        key = _side_files_key(path, session_uuid)
        if key is None or note.holds(key) is not None:
            return None
    except OSError as exc:
        return ItemOutcome(path.name, "error", f"unreadable: {exc}")
    outcome, folders = _sidecars_of(config, path, session_uuid)
    troubled = outcome is not None and outcome.action in {"error", "refused-sidecar"}
    if folders and not troubled:
        note.add(key, folders[0], 0)
    return outcome


def _sidecars_into(
    config: Config,
    folder: Path,
    path: Path,
    session_uuid: str | None,
    directory: Path | None,
    present: "list[str]",
    scan: "object",
) -> tuple[int, list[str], bool]:
    """Pass three's work for ONE archive folder of a session: its external
    stores, its sidecar dirs, its flat files, the 2026-12-09 extras, then its
    notice. Returns (written, refused, notice changed). Raises; the caller
    turns that into one named error item (R10)."""
    from cc_warehouse import archive, sidecars

    assert isinstance(scan, sidecars.SidecarScan)
    gathered_written, gathered_refused = _gather_external(config, folder, path, session_uuid)
    refused: list[str] = list(gathered_refused)
    written = gathered_written
    assert directory is not None or not present  # `present` is empty without a dir
    for name in present:
        copied = archive.copy_companion_dir(folder, name, cast(Path, directory) / name)
        written += copied.written
        refused.extend(f"{name}/{item}" for item in copied.refused)
        # THE AUDIT LOG, not only the report and the notice. The hook path has
        # always logged these; this path did not, so the one real refusal on
        # the operator's machine left `logs/capture.jsonl` empty while
        # `sidecars.json` and `ccw doctor` both showed it (found 2026-09-08,
        # by watching the live log with a control). The two records answer
        # different questions: the notice says what is true NOW for one
        # session, the log says what HAPPENED and when, across all of them,
        # and only the log can be counted afterwards.
        for item in copied.refused:
            capture.log_sidecar_trouble(config, session_uuid, "refused", name, item)
        for item in copied.errors:
            capture.log_sidecar_trouble(config, session_uuid, "error", name, item)
    if directory is not None:
        title_file = directory / archive.CUSTOM_TITLE_FILE
        if title_file.is_file():
            try:
                if archive.write_custom_title(
                    folder, title_file.read_bytes(), source=title_file
                ):
                    written += 1
            except OSError as exc:
                capture.log_sidecar_trouble(
                    config, session_uuid, "error", archive.CUSTOM_TITLE_FILE, str(exc)
                )
        for plain in sorted(sidecars.PLAIN_FILES):
            plain_file = directory / plain
            if not plain_file.is_file():
                continue
            try:
                if archive.write_session_file(
                    folder, plain, plain_file.read_bytes(), source=plain_file
                ):
                    written += 1
            except OSError as exc:
                capture.log_sidecar_trouble(config, session_uuid, "error", plain, str(exc))
        extra_written, extra_refused = capture.fold_session_extras(
            config, session_uuid, folder, directory
        )
        written += extra_written
        refused.extend(extra_refused)
    changed = archive.write_sidecar_notice(folder, scan, refused)
    return written, refused, changed


def _session_keyed_ids(walk_root: Path) -> frozenset[str]:
    """Session ids that the SESSION-KEYED stores hold, read once per sweep.

    Two scandirs for the whole machine (1,056 + 3 entries measured 2026-09-08),
    instead of two stats per catalogued session. It exists so pass three can OPEN a
    session that has file-history but no sidecar directory of its own, which the
    original candidate gate could not see at all.
    """
    from cc_warehouse import external

    home = external.home_for_transcript(walk_root / "x" / "y.jsonl")
    return frozenset(external.file_history_by_session(home)) | frozenset(
        external.todos_by_session(home)
    )


def _gather_external(
    config: Config, folder: Path, path: Path, session_uuid: str | None
) -> tuple[int, list[str]]:
    """Copy this session's file-history and todos into its archive folder (39b).

    Returns (written, refused): how many files were newly written, so the
    caller's own report and the build trigger both count them, and which
    relative names (prefixed like `_archive_sidecars`'s own companion-dir
    refusals, e.g. "file-history/<name>") were refused under R5, so the caller
    can fold them into its own `sidecars.json` notice and `refused-sidecar`
    outcome. Before this, a refusal here reached ONLY `logs/capture.jsonl`
    (this function already called `capture.log_sidecar_trouble` for it) - found
    by two independent red-team reviews, 2026-09-08. Best-effort per item
    (R10): one unreadable snapshot must not cost the other seven.
    """
    from cc_warehouse import archive, external

    if not config.archive_file_history:
        return 0, []
    home = external.home_for_transcript(path)
    written = 0
    refused: list[str] = []
    snapshots = external.file_history_dir(home, session_uuid)
    if snapshots is not None:
        copied = archive.copy_companion_dir(folder, external.FILE_HISTORY_DIR, snapshots)
        written += copied.written
        refused.extend(f"{external.FILE_HISTORY_DIR}/{item}" for item in copied.refused)
        for item in copied.refused:
            capture.log_sidecar_trouble(
                config, session_uuid, "refused", external.FILE_HISTORY_DIR, item
            )
    for todo in external.todo_files(home, session_uuid):
        try:
            outcome = archive.write_companion_file(
                folder, external.TODOS_DIR, Path(todo.name), todo.read_bytes()
            )
        except OSError:  # noqa: PERF203 - R10: name it and carry on
            continue
        if outcome == "wrote":
            written += 1
        elif outcome == "refused":
            refused.append(f"{external.TODOS_DIR}/{todo.name}")
            capture.log_sidecar_trouble(
                config, session_uuid, "refused", external.TODOS_DIR, todo.name
            )
    return written, refused


def _gather_pastes(
    config: Config, folder: Path, home: Path, uuid: str, hashes: "frozenset[str]"
) -> tuple[int, int, int]:
    """Copy this session's referenced paste-cache files into its folder (39e).

    Returns (written, missing, refused). `missing` means the source file is
    already gone from `paste-cache/` - a pre-existing, unrecoverable gap this
    code cannot close (272 of roughly 2,186 real externalised references
    measured already missing on the machine this was scoped against), counted
    rather than treated as an error (R10/F6: visible, never silent, but also
    never fatal for something that was already lost before this code ran).
    `refused` is a same-name-different-bytes collision under R5: this already
    reached `logs/capture.jsonl` via `capture.log_sidecar_trouble` below, but
    went nowhere else until the caller started counting it too (found by two
    independent red-team reviews, 2026-09-08).
    """
    from cc_warehouse import archive

    written = 0
    missing = 0
    refused = 0
    for content_hash in sorted(hashes):
        source = home / archive.PASTE_CACHE_DIR / f"{content_hash}.txt"
        try:
            data = source.read_bytes()
        except OSError:
            missing += 1
            continue
        outcome = archive.write_companion_file(
            folder, archive.PASTES_DIR, Path(f"{content_hash}.txt"), data
        )
        if outcome == "wrote":
            written += 1
        elif outcome == "refused":
            refused += 1
            capture.log_sidecar_trouble(
                config, uuid, "refused", archive.PASTES_DIR, f"{content_hash}.txt"
            )
    return written, missing, refused


def _log_sidecar_anomaly(
    config: Config, session_uuid: str | None, path: Path, scan: "object", refused: "list[str]"
) -> None:
    """Announce a new unknown sibling the sweep found, through capture's own
    announcer rather than a second copy of the same three sinks (R9).

    Guarded by the notice having actually CHANGED, so the daily job announces an
    anomaly once and then stays quiet about it forever after - the ticket 24.7
    lesson, which this project learned by printing ALERT every session on a
    perfectly healthy install."""
    from cc_warehouse import sidecars

    assert isinstance(scan, sidecars.SidecarScan)
    capture.announce_sidecar_anomaly(config, session_uuid, path.name, scan, refused)


class _Progress:
    """Where a guarded sweep has got to, so a stop can say what it left undone
    (W-20261002-A72). `left` counts the item in hand and every one after it in
    the same pass; `unrun` names the passes that never started."""

    PASSES = ("sessions", "sub-agents", "sidecars", "stranded", "history", "orphans")

    def __init__(self) -> None:
        self.stage = self.PASSES[0]
        self.total = 0
        self.index = 0

    def at(self, stage: str, total: int, index: int) -> None:
        self.stage, self.total, self.index = stage, total, index

    @property
    def left(self) -> int:
        return max(0, self.total - self.index)

    def unrun(self) -> tuple[str, ...]:
        return self.PASSES[self.PASSES.index(self.stage) + 1 :]


def _archive_stranded(
    config: Config,
    walk_root: Path,
    known: "dict[str, Path]",
    guard: "archive.RootGuard",
    progress: _Progress,
) -> list[ItemOutcome]:
    """Sidecar dirs with no transcript beside them (ruling (d)).

    Two destinations, and telling them apart is the refinement execution forced.
    A dir whose name matches a session the archive already holds goes into THAT
    session's folder - it is not homeless, its transcript simply moved. Only a dir
    the archive has never heard of goes under `_not-sessions/stranded-sidecars/`,
    where its name is recorded as a label and never trusted as identity (F4).

    `known` is `_archived_session_folders(config.archive_root)`, scanned ONCE by
    the caller and shared with `_process_history` (fix for the "scan once, join
    second" principle `_session_keyed_ids` already documents - this pass and that
    one used to each pay for their own full two-level archive-tree listing).

    Each dir is one item under the root guard (W-20261002-A72). Both lists are
    drawn from the SOURCE side up front, so a stop can count what is left.
    """
    from cc_warehouse import external, sidecars

    if config.archive_root is None or not config.archive_tool_results:
        return []
    archive_root = config.archive_root
    home = external.home_for_transcript(walk_root / "x" / "y.jsonl")
    history = (
        list(external.stranded_file_history(home, set(known)))
        if config.archive_file_history
        else []
    )
    dirs = [d for p in project_dirs(walk_root) for d in sidecars.stranded_dirs(p)]
    total = len(history) + len(dirs)
    outcomes: list[ItemOutcome] = []
    for index, stranded in enumerate(history):
        progress.at("stranded", total, index)
        outcome = guard.run(
            stranded.name,
            functools.partial(_archive_one_stranded_file_history, archive_root, stranded),
            _is_error,
        )
        if outcome is not None:
            outcomes.append(outcome)
    for index, stranded in enumerate(dirs, start=len(history)):
        progress.at("stranded", total, index)
        outcome = guard.run(
            stranded.name,
            functools.partial(_archive_one_stranded, archive_root, stranded, known),
            _is_error,
        )
        if outcome is not None:
            outcomes.append(outcome)
    return outcomes


def _archive_one_stranded(
    archive_root: Path, stranded: Path, known: "dict[str, Path]"
) -> ItemOutcome | None:
    """One stranded sidecar dir, into its known session's folder or under
    `_not-sessions/` (see `_archive_stranded`)."""
    from cc_warehouse import archive, sidecars

    wanted = sorted(sidecars.SESSION_SIDECARS - {archive.SUBAGENTS_DIR})
    try:
        folder = known.get(stranded.name)
        if folder is not None:
            written = sum(
                archive.copy_companion_dir(folder, name, stranded / name).written
                for name in wanted
                if (stranded / name).is_dir()
            )
            title_file = stranded / archive.CUSTOM_TITLE_FILE
            if title_file.is_file() and archive.write_custom_title(
                folder, title_file.read_bytes(), source=title_file
            ):
                written += 1
            for plain in sorted(sidecars.PLAIN_FILES):
                plain_file = stranded / plain
                if plain_file.is_file() and archive.write_session_file(
                    folder, plain, plain_file.read_bytes(), source=plain_file
                ):
                    written += 1
            trouble: list[str] = []
            for name, copied in sorted(archive.copy_session_extras(folder, stranded).items()):
                written += copied.written
                trouble.extend(f"{name}/{item}" for item in (*copied.refused, *copied.errors))
            note = f"; not copied: {', '.join(trouble)}" if trouble else ""
            if written:
                # Still `archived-sidecars` when something was also refused, so
                # the post-sweep build sees the folder changed.
                return ItemOutcome(
                    stranded.name, "archived-sidecars", f"{written} file(s) -> {folder}{note}"
                )
            if trouble:
                return ItemOutcome(stranded.name, "refused-sidecar", ", ".join(trouble))
            return None
        copied = archive.write_stranded_sidecars(archive_root, stranded)
    except Exception as exc:  # noqa: BLE001 - R10: name it and carry on
        return ItemOutcome(stranded.name, "error", f"{type(exc).__name__}: {exc}")
    if copied.written:
        return ItemOutcome(
            stranded.name, "archived-stranded-sidecars", f"{copied.written} file(s)"
        )
    return None


def _archive_one_stranded_file_history(archive_root: Path, stranded: Path) -> ItemOutcome | None:
    """Snapshots whose session the archive does not hold (39b, 42 of the live 1,056).

    Their session left `~/.claude/projects` before the archive ever saw it, so
    there is no folder to nest under and no transcript to decide identity from.
    Landed under `_not-sessions/` with the directory name recorded as a label,
    never used to invent a session folder - the same call ticket 38's ruling (d)
    made, for the same reason.
    """
    from cc_warehouse import archive

    try:
        copied = archive.write_stranded_file_history(archive_root, stranded)
    except Exception as exc:  # noqa: BLE001 - R10: name it and carry on
        return ItemOutcome(stranded.name, "error", f"{type(exc).__name__}: {exc}")
    if copied.written:
        return ItemOutcome(
            stranded.name, "archived-stranded-file-history", f"{copied.written} file(s)"
        )
    return None


def _process_history(
    config: Config,
    walk_root: Path,
    known: "dict[str, Path]",
    guard: "archive.RootGuard",
    progress: _Progress,
) -> list[ItemOutcome]:
    """Protect, split and gather from `~/.claude/history.jsonl`, once per run
    (39c/39d/39e).

    Unlike every other pass in this module, the whole-file half is not
    per-transcript: the file is shared by every session on the machine, so
    there is nothing to key a per-item pass on. Reads it exactly ONCE per
    sweep - the whole-file snapshot (39c), the per-session split into
    `prompts.jsonl` (39d), and the paste-cache gather (39e) all come from this
    same read, because a second parse of an 18k-line file per sweep is exactly
    the cost `external.py`'s own "scan once, join second" principle exists to
    avoid - reapplied here to a file's rows rather than a directory's entries.
    `known` (`_archived_session_folders(config.archive_root)`) is scanned once
    by the caller and shared with `_archive_stranded` for the same reason:
    both used to run their own full archive-tree listing per sweep.

    `--limit` bounds the transcript WALK only (see `sweep`'s own docstring);
    it never bounds this pass, which always reads and splits the whole
    `history.jsonl` regardless of how few transcripts a run was asked to
    consider. That is fine at any realistic or measured scale - a red-team
    review timed a synthetic 500k-session worst case at a couple of seconds -
    so there is no limiting logic here to bound something that costs nothing.

    Returns `[]` on an ordinary machine with no history yet, with no archive
    configured, or with `config.archive_history_prompts` off (ticket 39f: one
    switch for the whole pass, same shape as `archive_file_history` above it).
    The snapshot half reports nothing further once the current
    bytes are already snapshotted. The split half writes only into folders the
    archive already holds; a `sessionId` with no matching folder (a session
    that left `~/.claude/projects` before the archive saw it, ~14% measured in
    the ticket's own census) is silently skipped - it is not lost, because the
    whole-file snapshot just above is the backstop for exactly that case, and
    the ticket's own design notes say the split is allowed to be wrong and
    fixed later precisely because the snapshot is never touched. The
    paste-cache gather has the SAME "no matching folder, silently skipped"
    behaviour, for the same reason.

    W-20261002-A72: the snapshot, each session's prompts and each session's
    pastes are one item each under the root guard. A write that raises is now a
    named `error` item (R10) rather than an exception out of the whole sweep,
    because the guard can only retry a failure it is shown.
    """
    from cc_warehouse import archive, external

    if config.archive_root is None or not config.archive_history_prompts:
        return []
    archive_root = config.archive_root
    home = external.home_for_transcript(walk_root / "x" / "y.jsonl")
    try:
        data = (home / "history.jsonl").read_bytes()
    except OSError:
        return []

    prompts = [
        (uuid, lines, known[uuid])
        for uuid, lines in archive.split_history_by_session(data).items()
        if uuid in known
    ]
    pastes = [
        (uuid, hashes, known[uuid])
        for uuid, hashes in archive.paste_hashes_by_session(data).items()
        if uuid in known
    ]
    total = 1 + len(prompts) + len(pastes)
    outcomes: list[ItemOutcome] = []
    progress.at("history", total, 0)
    snapshot = guard.run(
        "history.jsonl", functools.partial(_snapshot_history, archive_root, data), _is_error
    )
    if snapshot is not None:
        outcomes.append(snapshot)
    for index, (uuid, lines, folder) in enumerate(prompts, start=1):
        progress.at("history", total, index)
        written = guard.run(uuid, functools.partial(_write_prompts, uuid, folder, lines), _is_error)
        if written is not None:
            outcomes.append(written)
    for index, (uuid, hashes, folder) in enumerate(pastes, start=1 + len(prompts)):
        progress.at("history", total, index)
        outcomes.extend(
            guard.run(
                uuid,
                functools.partial(_paste_item, config, folder, home, uuid, hashes),
                _any_error,
            )
        )
    return outcomes


def _any_error(outcomes: "list[ItemOutcome]") -> bool:
    return any(outcome.action == "error" for outcome in outcomes)


def _snapshot_history(archive_root: Path, data: bytes) -> ItemOutcome | None:
    """The whole-file `history.jsonl` snapshot (39c), when these bytes lack one."""
    from cc_warehouse import archive

    target = archive.history_snapshot_path(archive_root, data)
    try:
        if target.is_file():
            return None
        archive.write_history_snapshot(archive_root, data)
    except OSError as exc:
        return ItemOutcome("history.jsonl", "error", f"{type(exc).__name__}: {exc}")
    return ItemOutcome("history.jsonl", "archived-history-snapshot", str(target))


def _write_prompts(uuid: str, folder: Path, lines: bytes) -> ItemOutcome | None:
    """One session's `prompts.jsonl` (39d)."""
    from cc_warehouse import archive

    try:
        changed = archive.write_prompts(folder, lines)
    except OSError as exc:
        return ItemOutcome(uuid, "error", f"{type(exc).__name__}: {exc}")
    return ItemOutcome(uuid, "archived-prompts", str(folder)) if changed else None


def _paste_item(
    config: Config, folder: Path, home: Path, uuid: str, hashes: "frozenset[str]"
) -> list[ItemOutcome]:
    """One session's paste-cache gather (39e), as up to two outcomes."""
    try:
        written, missing, refused = _gather_pastes(config, folder, home, uuid, hashes)
    except OSError as exc:
        return [ItemOutcome(uuid, "error", f"{type(exc).__name__}: {exc}")]
    outcomes: list[ItemOutcome] = []
    if written:
        detail = f"{written} file(s) -> {folder}"
        if missing:
            detail += f", {missing} missing"
        outcomes.append(ItemOutcome(uuid, "archived-pastes", detail))
    elif missing:
        detail = f"{missing} hash(es) missing from paste-cache"
        outcomes.append(ItemOutcome(uuid, "pastes-missing", detail))
    # A SEPARATE outcome, appended IN ADDITION to whichever of the two
    # above fired: a session can have some pastes written, some missing
    # from paste-cache, and some refused as a collision, all in the same
    # run, and none of the three should suppress another (F6).
    if refused:
        outcomes.append(ItemOutcome(uuid, "pastes-refused", f"{refused} paste(s) refused"))
    return outcomes


def _plan_history(config: Config, walk_root: Path) -> list[ItemOutcome]:
    """What `_process_history` WOULD do, writing nothing (`--dry-run`)."""
    from cc_warehouse import archive, external

    if config.archive_root is None or not config.archive_history_prompts:
        return []
    home = external.home_for_transcript(walk_root / "x" / "y.jsonl")
    try:
        data = (home / "history.jsonl").read_bytes()
    except OSError:
        return []

    outcomes: list[ItemOutcome] = []
    target = archive.history_snapshot_path(config.archive_root, data)
    if not target.is_file():
        outcomes.append(ItemOutcome("history.jsonl", "would-archive-history-snapshot", str(target)))

    known = _archived_session_folders(config.archive_root)
    for uuid, lines in archive.split_history_by_session(data).items():
        folder = known.get(uuid)
        if folder is None:
            continue
        prompts_path = folder / archive.PROMPTS_FILE
        existing = prompts_path.read_bytes() if prompts_path.is_file() else None
        if existing != lines:
            outcomes.append(ItemOutcome(uuid, "would-archive-prompts", str(folder)))

    for uuid, hashes in archive.paste_hashes_by_session(data).items():
        folder = known.get(uuid)
        if folder is None:
            continue
        would = 0
        for content_hash in hashes:
            source = home / archive.PASTE_CACHE_DIR / f"{content_hash}.txt"
            if not source.is_file():
                continue
            target_paste = folder / archive.PASTES_DIR / f"{content_hash}.txt"
            if target_paste.is_file() and target_paste.read_bytes() == source.read_bytes():
                continue
            would += 1
        if would:
            outcomes.append(ItemOutcome(uuid, "would-archive-pastes", f"{would} file(s)"))
    return outcomes


def _plan_sidecars(config: Config, walk_root: Path, wanted: "list[Path]") -> list[ItemOutcome]:
    """What pass three WOULD do, writing nothing (`--dry-run`).

    Reads directory entries only and never opens the catalog, so it cannot
    materialise the warehouse it is describing - the property `plan()`'s own
    docstring exists to protect.
    """
    from cc_warehouse import sidecars

    if config.archive_root is None or not config.archive_tool_results:
        return []
    outcomes: list[ItemOutcome] = []
    names_by_dir: dict[Path, frozenset[str]] = {}
    keyed = _session_keyed_ids(walk_root)
    for path in wanted:
        names = names_by_dir.setdefault(path.parent, _sidecar_dir_names(path.parent))
        if not _sidecar_candidate(path, names, keyed):
            continue
        directory = path.parent / (path.stem if path.stem in names else path.name.split(".", 1)[0])
        file_names = {sidecars.CUSTOM_TITLE_FILE, sidecars.PRECOMPACT_FILE, *sidecars.PLAIN_FILES}
        dir_names = sidecars.SESSION_SIDECARS - {"subagents"} - file_names
        present = [name for name in sorted(dir_names) if (directory / name).is_dir()]
        present.extend(name for name in sorted(file_names) if (directory / name).is_file())
        if (directory / sidecars.SUBAGENTS_DIR / sidecars.MODEL_CALLS_DIR).is_dir():
            present.append(sidecars.MODEL_CALLS_DIR)
        if present:
            outcomes.append(
                ItemOutcome(path.name, "would-archive-sidecars", ", ".join(present))
            )
    for project_dir in project_dirs(walk_root):
        outcomes.extend(
            ItemOutcome(d.name, "would-archive-sidecars", "no transcript beside this dir")
            for d in sidecars.stranded_dirs(project_dir)
        )
    return outcomes


def _in_window(path: Path, keep: "Callable[[str | None], bool] | None") -> bool:
    """Whether this transcript's R12 FIRST timestamp falls inside the window.

    Read from the PAYLOAD, never from the file's mtime (R12): a copied or
    restored transcript keeps its recorded time and would otherwise sweep into
    the wrong window. An unreadable or timestamp-less file is left OUT of a
    bounded window and swept by the next unwindowed run, because narrowing an
    import must never be the thing that loses a session.
    """
    if keep is None:
        return True
    try:
        return keep(parser.parse_session(path.read_bytes()).first_ts)
    except OSError:
        return False


def source_transcripts(
    walk_root: Path | None = None, *, include_project_memory: bool = False
) -> tuple[list[Path], list[Path]]:
    """(session transcripts, sub-agent transcripts) under the source tree.

    Filtering on the `agent-` prefix is legitimate HERE AND ONLY HERE. The F4
    fence (test_no_module_identifies_a_subagent_by_filename) exempts this module
    by name, on the stated ground that it walks a source tree: "sweep may FILTER
    on the prefix, but nothing may DECIDE what a payload is from its name."

    Callers that need the split ask for it here rather than re-deriving it, so
    the prefix lives in one file (R9). This is a CHEAP name-based split for
    counting and ordering; identity is still decided from content by
    archive.is_subagent, which is what protects the parent transcript from being
    overwritten (ticket 21a).
    """
    root = walk_root if walk_root is not None else _default_source()
    found, _errors = _walk_source(
        root, skip_agents=False, include_project_memory=include_project_memory
    )
    sessions = [p for p in found if not p.name.startswith(_AGENT_PREFIX)]
    subagents = [p for p in found if p.name.startswith(_AGENT_PREFIX)]
    return sessions, subagents


def cataloged_hashes_readonly(root: Path) -> frozenset[str]:
    """Session hashes already captured, WITHOUT creating anything (ticket 23).

    PUBLIC since ticket 25.4: `ccw import --dry-run` needs the same read-only
    answer, and a second implementation would be a second chance to reintroduce
    the create-on-read defect this function exists to avoid (R9).

    `_cataloged_hashes` goes through `catalog.open_catalog`, whose docstring says
    "creating if needed" - which is right for a real sweep and fatal for a
    rehearsal, because it would leave a database behind on a warehouse that does
    not exist yet. An absent catalog means nothing has been captured, so every
    candidate is new.
    """
    path = root / "catalog.sqlite"
    if not path.is_file():
        return frozenset()
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        return frozenset()
    try:
        rows = cast(
            list[tuple[object, ...]], conn.execute("SELECT hash FROM session").fetchall()
        )
    except sqlite3.Error:
        return frozenset()
    finally:
        conn.close()
    return frozenset(cast(str, row[0]) for row in rows)


# A dry-run outcome: a sub-agent the real sweep would compare with its
# archived copy. Kept apart from `would-store`, which it is not (#8701).
WOULD_CHECK_SUBAGENT = "would-check-subagent"


def plan(
    config: Config,
    source: Path | None = None,
    window: "Callable[[str | None], bool] | None" = None,
    limit: int | None = None,
) -> BatchReport:
    """What a real sweep WOULD do, writing nothing at all (`--dry-run`).

    THE PROPERTY, and it is the whole reason this is a separate function rather
    than a flag threaded through `sweep`: a rehearsal must not touch the
    warehouse. Two paths in the real sweep would, and neither is obvious from
    reading it:

        store.acquire_lock       does lock.parent.mkdir(parents=True), so taking
                                 the sweep lock CREATES <root>/locks/
        catalog.open_catalog     creates catalog.sqlite when absent

    So this takes no lock and opens the catalog read-only. Not locking is safe
    because nothing is mutated; the cost is that a concurrent real sweep could
    make the report stale, which is the honest trade for a report that cannot
    itself change the thing it describes.

    Each candidate is named, because a count alone cannot be checked against the
    run that follows it. Outcomes carry `would-store` or `would-skip` rather than
    `stored`, so a plan is never mistaken for a result in the same report shape.
    """
    walk_root = source if source is not None else _default_source()
    transcripts, outcomes = _walk_source(
        walk_root,
        skip_agents=not config.archive_subagents,
        limit=limit,
        skip_workflow_files=_files_workflow_files(config),
    )
    already = cataloged_hashes_readonly(config.root)
    wanted = [p for p in transcripts if _in_window(p, window)]
    from cc_warehouse import archive

    for path in wanted:
        try:
            data = path.read_bytes()
        except OSError as exc:
            outcomes.append(ItemOutcome(path.name, "error", f"{type(exc).__name__}: {exc}"))
            continue
        digest = store.sha256_hex(data)
        if digest in already:
            action = "would-skip"
        elif archive.is_subagent(data):
            # No catalog row ever, so never "known": the real sweep compares it
            # with its archived copy and reports it unchanged (#8701).
            action = WOULD_CHECK_SUBAGENT
        else:
            action = "would-store"
        outcomes.append(ItemOutcome(path.name, action, str(path)))
    outcomes.extend(_plan_sidecars(config, walk_root, wanted))
    outcomes.extend(_plan_history(config, walk_root))
    outcomes.extend(_plan_memory(config, walk_root))
    outcomes.extend(
        ItemOutcome(path.name, "would-store", str(path))
        for path in _orphan_object_paths(config.root, already)
    )
    return BatchReport(tuple(outcomes))


def sweep(
    config: Config,
    source: Path | None = None,
    window: "Callable[[str | None], bool] | None" = None,
    limit: int | None = None,
) -> BatchReport:
    """Capture whatever the hook missed, then adopt orphan store objects (slice 5).

    Walks `source` (default ~/.claude/projects), skipping agent-* transcripts, and hands
    each file to capture.capture_transcript under a locks/sweep O_EXCL lock; item failures
    (including a source subdirectory that cannot be listed) are reported and the batch
    continues (R5/R10). A live lock holder makes the sweep a no-op that reports a lock-held
    refusal and captures nothing (R14/F3). After the source walk, store objects with no
    catalog row are re-adopted through the same routine (DESIGN section 13). Sources are
    read-only throughout (F9).

    A `window` narrows the import to sessions whose R12 first timestamp falls
    inside it (DESIGN 15 entry, block 5). Safe on sweep precisely because import
    is ADDITIVE and re-runnable: narrowing loses nothing, since a later
    unwindowed sweep still picks up whatever was skipped. That is the property
    `ccw build` lacks, which is why block 5 refuses the pair there.

    CHEAP PRE-FILTER (ticket 31.3), before anything else runs for a candidate:
    its content hash is checked against a snapshot of the catalog taken once,
    up front. A hit is reported `skipped_unchanged` (R10) without ever
    reaching `_is_subagent_file`'s JSON parse, `capture_transcript`, a
    per-hash lock, or a database write - the machinery measured 2026-08-20 to
    dominate a daily run's real cost, not the read+hash itself (see
    harness/tickets/31-sweep-full-corpus-cost.md). The snapshot is taken
    ONCE and never updated mid-run: a session captured elsewhere DURING this
    sweep is simply absent from it and takes the full path (fails toward more
    work, never less), and two identical files both new to this run still go
    stored + duplicate-invocation exactly as before, because neither is in
    the snapshot yet either. R1 is unaffected (the hash decided is the same
    one `capture._capture_locked` decides on) and so is R9 (capture_transcript
    remains the only thing that stores or catalogs).

    `limit` (ticket 28.3, `ccw sweep --limit N`) caps the WALK to the first N
    transcripts in sorted order, for exercising a slice of a large source tree
    (a real deployment can be tens of thousands of files) rather than the whole
    thing. It bounds candidates considered, not sessions stored: some of the N
    may already be `skipped_unchanged`. The orphan-object catch-up pass below is
    unaffected - it reads `objects/`, not the source tree, and is not the cost
    this flag exists to bound."""
    walk_root = source if source is not None else _default_source()
    # Ticket 44a: an unproven archive root refuses the whole run BEFORE the lock
    # or any capture, so not even the vault or the catalog moves. Capturing into
    # the vault alone and archiving later would leave a batch of sessions the
    # archive silently lacks, which is the fork this check exists to prevent.
    from cc_warehouse import archive

    refused = archive.root_refusal(config)
    if refused is not None:
        return refused
    if not store.acquire_lock(config.root, _SWEEP_LOCK):
        return BatchReport(
            (ItemOutcome(_LOCK_HELD_ITEM, LOCK_HELD_ACTION, "sweep lock held by a live holder"),)
        )
    try:
        transcripts, outcomes = _walk_source(
            walk_root,
            skip_agents=not config.archive_subagents,
            limit=limit,
            skip_workflow_files=_files_workflow_files(config),
        )
        already_known = _cataloged_hashes(config.root)
        repair_heads = _multi_version_heads(config) if config.archive_root else {}
        # Red-team R7: when a build is owed, file each head that has no
        # archive folder during THIS pass, so the sub-agent pass below finds
        # its parent. One stat per skipped head, and only on an owed night.
        owed = config.archive_root is not None and archive.archive_owed(config.root)
        owed_heads = _all_heads(config) if owed else {}
        # W-20261002-A72: every item that WRITES into the archive goes through
        # the root guard, which pauses the run while the share is away instead
        # of failing every item after it. Items that write nothing (the
        # `skipped_unchanged` ~30k a night) never pay for the check.
        guard = archive.RootGuard(config, "sweep")
        progress = _Progress()
        # TWO PASSES, and the order is load-bearing. A sub-agent nests inside
        # its parent's folder, so the parent has to exist first; a single pass in
        # filename order files most sub-agents as orphans purely because they
        # sorted earlier. Sessions first, sub-agents second.
        wanted = [p for p in transcripts if _in_window(p, window)]
        deferred: list[Path] = []
        skipped = 0
        skip_elapsed_ms = 0
        try:
            for index, path in enumerate(wanted):
                progress.at("sessions", len(wanted), index)
                start = time.monotonic()
                digest = _content_hash(path)
                if digest is None and _packed_away(path):
                    outcomes.append(ItemOutcome(path.name, PACKED, ""))
                    continue
                if digest is not None and digest in already_known:
                    outcomes.append(ItemOutcome(path.name, "skipped_unchanged", ""))
                    skipped += 1
                    skip_elapsed_ms += _elapsed_ms(start)
                    owed_head = owed_heads.get(digest)
                    if owed_head is not None and not _owed_head_dir(config, owed_head).is_dir():
                        filed = guard.run(
                            path.name,
                            functools.partial(_file_owed_head, config, path, owed_head),
                            _is_error,
                        )
                        if filed is not None:
                            # One item, one outcome: it replaces this path's
                            # `skipped_unchanged`, so the counts stay right.
                            outcomes[-1] = filed
                    if digest in repair_heads:
                        repaired = guard.run(
                            path.name,
                            functools.partial(
                                _repair_head_jsonl, config, path, repair_heads[digest]
                            ),
                            _is_error,
                        )
                        if repaired is not None:
                            outcomes.append(repaired)
                    continue
                if _is_subagent_file(path):
                    deferred.append(path)
                    continue
                outcomes.append(_capture_item(config, path, guard))
            note = _filed_note(config)
            try:
                for index, path in enumerate(deferred):
                    progress.at("sub-agents", len(deferred), index)
                    outcome, via_capture = guard.run(
                        path.name,
                        functools.partial(_subagent_attempt, config, path, note),
                        _subagent_failed,
                    )
                    if via_capture and outcome.action == "error":
                        _log_item_failure(config, path, outcome.detail)
                    outcomes.append(outcome)
            finally:
                _save_note(note)
            # PASS THREE (ticket 38), over EVERY session path the walk yielded,
            # including the ones the pre-filter reported `skipped_unchanged`. A
            # sidecar can arrive after the last capture with the transcript's hash
            # unchanged, so a pass that only looked at newly stored sessions would
            # never see it - which is exactly how 1,067 directories went uncopied
            # for four months. Runs LAST because a sidecar nests inside its
            # session's folder and the folder has to exist first (ticket 21.4's
            # lesson).
            names_by_dir: dict[Path, frozenset[str]] = {}
            keyed = _session_keyed_ids(walk_root)
            for index, path in enumerate(wanted):
                progress.at("sidecars", len(wanted), index)
                names = names_by_dir.setdefault(path.parent, _sidecar_dir_names(path.parent))
                if not _sidecar_candidate(path, names, keyed):
                    continue
                handled = guard.run(
                    path.name, functools.partial(_archive_sidecars, config, path), _is_error
                )
                if handled is not None:
                    outcomes.append(handled)
            if limit is None and window is None:
                outcomes.extend(_archive_packed_sidecars(config, walk_root, guard, progress))
            # SCAN ONCE, JOIN TWICE: `_archive_stranded` and `_process_history`
            # both need "every archived session's uuid mapped to its folder", so
            # it is read here, once, instead of each pass paying for its own full
            # two-level archive-tree listing.
            progress.at("stranded", 0, 0)
            known = _known_folders(config, guard)
            outcomes.extend(_archive_stranded(config, walk_root, known, guard, progress))
            # ONE READ, WHOLE-MACHINE (ticket 39c/39d). `history.jsonl` is not
            # session-keyed like everything above it: it is read once here, after
            # every session folder above already exists, so the per-session split
            # has somewhere to write.
            progress.at("history", 0, 0)
            outcomes.extend(_process_history(config, walk_root, known, guard, progress))
            progress.at("memory", 0, 0)
            outcomes.extend(_archive_memory(config, walk_root, guard))
            progress.at("orphans", 0, 0)
            orphans = _orphan_object_paths(config.root, _cataloged_hashes(config.root))
            for index, path in enumerate(orphans):
                progress.at("orphans", len(orphans), index)
                outcomes.append(_capture_item(config, path, guard))
        except archive.RootLost:
            # The root did not come back within the cap: ONE outcome for the
            # whole stop, never a failure per item it left (the ruling).
            left = progress.left + (len(deferred) if progress.stage == "sessions" else 0)
            outcomes.append(guard.lost_outcome(left, progress.unrun()))
        outcomes.extend(guard.pauses)
        if skipped:
            _record_sweep_unchanged(config.root, skipped, skip_elapsed_ms)
        return BatchReport(tuple(outcomes))
    finally:
        store.release_lock(config.root, _SWEEP_LOCK)


_MEMORY_UNCHANGED = "unchanged-memory"


def _encoded_project_name(cwd: str) -> str:
    """Claude Code's project dir name for a working folder: every character
    that is not a letter or digit becomes a dash (measured on this machine's
    tree, e.g. `.../COWORK/workos_talk` -> `...-COWORK-workos-talk`)."""
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


def _memory_labels(
    config: Config, memory_dirs: "list[Path]"
) -> dict[Path, tuple[str, int]]:
    """Each project dir's archive label and how many catalog sessions back it.

    FIRST by the transcripts in the dir: their file stems FIND catalog rows
    (the label itself is the catalog's, never derived from the dir's encoded
    name, which gives a different label for 42 of 43). THEN, for a dir whose
    transcripts are all gone (5 real ones on 2026-11-02), by the working folder
    the catalog recorded for each session. The label most rows carry wins, ties
    by name, so a dir whose sessions sit under two labels still lands in one.
    """
    out: dict[Path, tuple[str, int]] = {}
    if not memory_dirs:
        return out
    conn = catalog.open_catalog(config.root)
    try:
        by_cwd: dict[str, dict[str, int]] = {}
        cwd_rows = cast(
            list[tuple[object, ...]],
            conn.execute(
                "SELECT s.cwd, p.label, COUNT(*) FROM session s JOIN project p"
                " ON p.id = s.project_id WHERE s.cwd IS NOT NULL GROUP BY s.cwd, p.label"
            ).fetchall(),
        )
        for cwd, label, count in cwd_rows:
            slot = by_cwd.setdefault(_encoded_project_name(str(cwd)), {})
            slot[str(label)] = slot.get(str(label), 0) + cast(int, count)
        for project_dir in memory_dirs:
            counts: dict[str, int] = {}
            stems = [p.stem for p in project_dir.glob("*.jsonl")]
            for start in range(0, len(stems), 500):
                chunk = stems[start : start + 500]
                marks = ",".join("?" * len(chunk))
                rows = cast(
                    list[tuple[object, ...]],
                    conn.execute(
                        "SELECT p.label, COUNT(*) FROM session s JOIN project p"
                        f" ON p.id = s.project_id WHERE s.session_uuid IN ({marks})"
                        " GROUP BY p.label",
                        chunk,
                    ).fetchall(),
                )
                for label, count in rows:
                    counts[str(label)] = counts.get(str(label), 0) + cast(int, count)
            if not counts:
                counts = dict(by_cwd.get(project_dir.name, {}))
            if counts:
                out[project_dir] = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0]
    finally:
        conn.close()
    return out


def _archive_memory(
    config: Config, walk_root: Path, guard: "archive.RootGuard"
) -> list[ItemOutcome]:
    """Copy each project's Claude Code memory into the archive.

    One outcome per project with anything new. Never deletes (the 2026-11-02
    ruling). Where it goes:

      a label the catalog knows      <label>/_memory/
      a second dir with that label   <label>/_memory/_from-<dir>/   (the dir
                                     with the most sessions keeps the plain
                                     path, so no two overwrite each other)
      no label at all                _not-sessions/memory/<dir>/_memory/
    """
    from cc_warehouse import archive

    if config.archive_root is None or not config.archive_project_memory:
        return []
    archive_root = config.archive_root
    memory_dirs = [
        d for d in project_dirs(walk_root) if archive.memory_files(d / sidecars.MEMORY_DIR)
    ]
    try:
        labels = _memory_labels(config, memory_dirs)
    except Exception as exc:  # noqa: BLE001 - R10: name it and carry on
        return [ItemOutcome("memory", "error", f"memory labels: {exc}")]
    owner: dict[str, Path] = {}
    for project_dir, (label, _count) in sorted(
        labels.items(), key=lambda kv: (-kv[1][1], kv[0].name)
    ):
        owner.setdefault(label, project_dir)
    outcomes: list[ItemOutcome] = []
    for project_dir in memory_dirs:
        found = labels.get(project_dir)
        label = found[0] if found else None
        sub = (
            ""
            if label is None or owner.get(label) == project_dir
            else f"{archive.MEMORY_SHARED_PREFIX}{project_dir.name}"
        )
        base = archive.memory_base(archive_root, label, project_dir.name)
        outcome = guard.run(
            project_dir.name,
            functools.partial(
                _copy_memory,
                archive_root,
                base,
                project_dir / sidecars.MEMORY_DIR,
                sub,
                project_dir.name,
            ),
            _is_error,
        )
        if outcome.action != _MEMORY_UNCHANGED:
            outcomes.append(outcome)
    return outcomes


def _copy_memory(
    archive_root: Path, base: Path, memory_dir: Path, sub: str, item: str
) -> ItemOutcome:
    from cc_warehouse import archive

    done = archive.archive_project_memory(base, memory_dir, sub, archive_root=archive_root)
    if done.errors:
        return ItemOutcome(item, "error", "; ".join(done.errors))
    if not done.written and not done.versions:
        return ItemOutcome(item, _MEMORY_UNCHANGED, "")
    where = f"{base.name}/{sub}" if sub else base.name
    return ItemOutcome(
        item, "archived-memory", f"{done.written} latest, {done.versions} version(s) -> {where}"
    )


def _plan_memory(config: Config, walk_root: Path) -> list[ItemOutcome]:
    """What the memory pass WOULD look at (`--dry-run`): the projects whose
    `memory/` holds files. Reads directory entries only; the label needs the
    catalog, so the plan names the source dir, not the archive folder."""
    from cc_warehouse import archive

    if config.archive_root is None or not config.archive_project_memory:
        return []
    out: list[ItemOutcome] = []
    for project_dir in project_dirs(walk_root):
        files = archive.memory_files(project_dir / sidecars.MEMORY_DIR)
        if files:
            out.append(
                ItemOutcome(project_dir.name, "would-archive-memory", f"{len(files)} file(s)")
            )
    return out


def _filed_note(config: Config) -> filed.FiledSubagents | None:
    """The note of sub-agents already filed, or None where it would hide work:
    with `render_subagent_projections` the pages must be compared as well."""
    if config.archive_root is None or config.render_subagent_projections:
        return None
    return filed.FiledSubagents(config.root, config.archive_root)


def _save_note(note: filed.FiledSubagents | None) -> None:
    """A note that cannot be saved costs the next sweep its time, never an item."""
    if note is None:
        return
    try:
        note.save()
    except OSError as exc:
        print(f"sweep: {note.name}: not recorded: {exc}", file=sys.stderr)


def _subagent_failed(result: tuple[ItemOutcome, bool]) -> bool:
    return result[0].action == "error"


def _known_folders(config: Config, guard: "archive.RootGuard") -> dict[str, Path]:
    """`_archived_session_folders`, taken while the root is proven.

    A listing taken while the share is away is empty or partial, and the
    stranded pass would then file a KNOWN session's sidecars under
    `_not-sessions/`. So the listing is one guarded item whose result is always
    re-checked: when the root is gone right after it, the guard waits and lists
    again (W-20261002-A72)."""
    if config.archive_root is None:
        return {}
    return guard.run(
        "the archive listing",
        functools.partial(_archived_session_folders, config.archive_root),
        _always_recheck,
    )


def _always_recheck(_listing: object) -> bool:
    return True


# ---------------------------------------------------------------------------
# The heartbeat (Network_Plan close.md item 6, 28 Nov 2026)
# ---------------------------------------------------------------------------

HEARTBEAT_LOCAL = "heartbeat.json"
SHARE_WRITTEN = "written"
SHARE_UNREACHABLE = "unreachable"


# When a sweep last wrote the share. Only in a heartbeat a send left, whose own times are
# the server's yes: a later sweep and `ccw doctor` must not take those for its own.
SHARE_SWEPT = "share_swept_at"
# A send leaves a heartbeat no more often than this, and that is not only thrift: a job
# that starts when the file changes, and sends, would otherwise start itself for ever.
SENT_BEAT_SECONDS = 12 * 3600.0


def write_sent_heartbeat(config: Config, at: float) -> None:
    """On a machine that only sends: the server said yes at `at`, so the archive was
    written. Who reads the heartbeat to see that the archive is kept goes on working
    (#11540, stage 3). Raises OSError."""
    import socket

    import cc_warehouse

    path = config.root / HEARTBEAT_LOCAL
    before = _previous_heartbeat(path)
    written = before.get("share_written_at")
    try:
        age = at - datetime.fromisoformat(str(written)).timestamp()
    except ValueError:
        age = None
    if age is not None and 0 <= age < SENT_BEAT_SECONDS:
        return
    now = datetime.fromtimestamp(at, UTC).isoformat()
    beat: dict[str, object] = {
        "machine": socket.gethostname(),
        "at": now,
        "ccw_version": cc_warehouse.__version__,
        "items": 0,
        "stored": 0,
        "failed": 0,
        "share": SHARE_WRITTEN,
        "share_written_at": now,
        SHARE_SWEPT: before.get(SHARE_SWEPT, written),
    }
    if config.archive_root is not None:
        beat["archive_root"] = str(config.archive_root)
    if isinstance(unfiled := before.get("unfiled"), int):
        beat["unfiled"] = unfiled
    store.atomic_write(path, (json.dumps(beat, indent=2) + "\n").encode())


def was_send_only(root: Path) -> bool:
    """Whether the last heartbeat here was left by a send and not by a sweep."""
    return SHARE_SWEPT in _previous_heartbeat(root / HEARTBEAT_LOCAL)


def _previous_heartbeat(path: Path) -> dict[str, object]:
    """The last local heartbeat, or {} when there is none readable."""
    try:
        loaded: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return cast(dict[str, object], loaded) if isinstance(loaded, dict) else {}


def write_heartbeat(
    config: Config,
    *,
    items: int,
    stored: int,
    failed: int,
    unfiled: int | None,
    started_at: datetime | None = None,
) -> str:
    """Write the heartbeat after a sweep that kept its archive root; return the
    share state written ("written" or "unreachable").

    THE CONTRACT (plan 2026-11-28-ccw-share-sweep-side.md, read by `ccw
    doctor`): keys machine, at, ccw_version, items, stored, failed,
    archive_root, share, and share_written_at (this sweep's `at` when the share
    was written; carried from the previous LOCAL heartbeat when it was not;
    absent when the share has never been written), and unfiled (heads whose
    archive folder is not current after this sweep's build, from the build's
    own outcomes; carried from the previous local heartbeat when this sweep
    ran no build, since nothing was mirrored; absent when there is none).
    `started_at` is when the sweep began and `at` when it ended, so a reader can
    tell the night's own sweep from a later one (#11540); absent when the caller
    gives none.

    TWO COPIES. `<archive_root>/_heartbeat.json` on the share, written only
    while `root_problem` proves the root at that moment, so a bare mount point
    is never written into; and `<warehouse root>/heartbeat.json`, the copy
    doctor reads, written every time, even when the share write failed. A
    failed share write is one line in capture.jsonl and never fails the sweep.
    Both are written as a temp file then a replace (R2; never a `._` name)."""
    import socket

    import cc_warehouse
    from cc_warehouse import archive

    archive_root = config.archive_root
    assert archive_root is not None
    at = datetime.now(UTC).isoformat()
    local = config.root / HEARTBEAT_LOCAL
    before = _previous_heartbeat(local)
    previous = before.get(SHARE_SWEPT, before.get("share_written_at"))
    previous = previous if isinstance(previous, str) else None
    if unfiled is None:
        carried = before.get("unfiled")
        unfiled = carried if isinstance(carried, int) else None
    beat: dict[str, object] = {
        "machine": socket.gethostname(),
        "at": at,
        "ccw_version": cc_warehouse.__version__,
        "items": items,
        "stored": stored,
        "failed": failed,
        "archive_root": str(archive_root),
        "share": SHARE_WRITTEN,
        "share_written_at": at,
    }
    if started_at is not None:
        beat["started_at"] = started_at.isoformat()
    if unfiled is not None:
        beat["unfiled"] = unfiled
    problem = archive.root_problem(
        archive_root, config.archive_timezone, warehouse_root=config.root
    )
    if problem is None:
        try:
            store.atomic_write(
                archive_root / archive.HEARTBEAT_REMOTE,
                (json.dumps(beat, indent=2) + "\n").encode(),
            )
        except OSError as exc:
            problem = str(exc)
    if problem is not None:
        beat["share"] = SHARE_UNREACHABLE
        if previous is None:
            del beat["share_written_at"]
        else:
            beat["share_written_at"] = previous
        try:
            notify.append_log(
                config,
                {
                    "at": at,
                    "status": "error",
                    "session": None,
                    "project": None,
                    "message": f"sweep: {archive.HEARTBEAT_REMOTE} not written: {problem}",
                    "elapsed_ms": None,
                },
            )
        except Exception:  # noqa: BLE001 - a log sink may never fail the sweep
            pass
    try:
        config.root.mkdir(parents=True, exist_ok=True)
        store.atomic_write(local, (json.dumps(beat, indent=2) + "\n").encode())
    except OSError as exc:
        print(f"sweep: {HEARTBEAT_LOCAL}: not written: {exc}", file=sys.stderr)
    return str(beat["share"])
