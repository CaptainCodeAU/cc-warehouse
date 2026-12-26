"""ccw status and ccw verify surfaces (slice 9).

status reads the catalog (the session table for listings/counts/size) plus
logs/capture.jsonl (for recent errors, per DESIGN section 7's "catalog + log"
contract, ticket 42 #4); it opens no stored payload under objects/
(FINDINGS F5, rule R6), holds no write handle, and removes nothing (R2/R4 fences).
verify wraps the slice-1 store.verify_walk and cross-checks the catalog against the
objects in both directions; it re-implements no hashing (R9/F8) and mutates nothing in
the store (R4).
"""

import json
import os
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from cc_warehouse import build, catalog, filed, parallel, sidecars, store, sweep
from cc_warehouse.config import Config
from cc_warehouse.reports import BatchReport, ItemOutcome

# Ticket 44b: the corpus-wide coverage figures `ccw doctor` used to compute by
# walking every archive folder are now written here by `ccw sweep`, which walks
# the tree anyway, and doctor prints them with their age. Lives under the
# warehouse root (local, beside the catalog), never under archive_root.
COVERAGE_NAME = "coverage.json"
_COVERAGE_SCHEMA = 1

# How many rows the human status summary lists at a glance; the CLI could widen these
# with flags in a later slice.
_RECENT_LIMIT = 10
_ERROR_LIMIT = 5


@dataclass(frozen=True)
class SessionListing:
    short: str
    label: str
    summary: str
    captured_at: str


def recent_sessions(config: Config, limit: int = 10) -> list[SessionListing]:
    """Recent captures from the catalog, newest first; opens zero stored payloads (F5).

    Reads catalog.sqlite only: one SELECT over the session table left-joined to project
    for the label, ordered by captured_at then rowid so the order stays stable when two
    rows share a capture time. No object under objects/ and no size stat are touched
    here; the listing is a pure catalog read (R6/F5)."""
    conn = catalog.open_catalog(config.root)
    try:
        rows = cast(
            list[tuple[str, str, str, str]],
            conn.execute(
                "SELECT s.short, COALESCE(p.label, ''),"
                " COALESCE(s.summary, ''), COALESCE(s.captured_at, '')"
                " FROM session AS s LEFT JOIN project AS p ON s.project_id = p.id"
                " ORDER BY s.captured_at DESC, s.rowid DESC"
                " LIMIT ?",
                (limit,),
            ).fetchall(),
        )
    finally:
        conn.close()
    return [
        SessionListing(short=row[0], label=row[1], summary=row[2], captured_at=row[3])
        for row in rows
    ]


# Claude Code names a transcript `<uuid>.jsonl` and a sub-agent `agent-<id>.jsonl`.
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_JSONL_SUFFIX = ".jsonl"


def archived_session_uuids(archive_root: Path | None) -> set[str]:
    """Every archived session's uuid, by folder-name walk alone (ticket 42 #5).

    A FILTER, never an identity by itself (F4): a name match only means "a folder with
    this uuid tail exists", not that its payload is intact or belongs to this session --
    callers that need to KNOW, not just filter, still open the folder (or query the
    catalog) themselves. Deliberately NOT shared with `uncaptured_gap`'s own walk just
    below, which needs sub-agent ids from the SAME pass and would otherwise cost that
    hot path a second full archive walk to get this set alone; the two are near-twins by
    necessity (Claude Code's own `<stamp>_<uuid>` naming, not a choice either owns), the
    same shape doctor.py already accepts for lock-name literals it cannot import either.
    Reads directory entries only; nothing is created, including the archive root itself.
    """
    archived: set[str] = set()
    if archive_root is None or not archive_root.is_dir():
        return archived
    for label_dir in archive_root.iterdir():
        if not label_dir.is_dir() or label_dir.name in build.RESERVED_LABELS:
            continue
        for session_dir in label_dir.iterdir():
            if not session_dir.is_dir():
                continue
            _stamp, _sep, tail = session_dir.name.partition("_")
            if _UUID_RE.match(tail):
                archived.add(tail)
    return archived


@dataclass(frozen=True)
class UncapturedGap:
    """How far the archive is behind the source tree, and by what instrument.

    `archived_root` is None when no `archive_root` is configured, which is a
    DIFFERENT state from a gap of zero: with no archive there is nothing to be
    behind, and reporting every session as uncaptured would be both alarming and
    false. Callers must distinguish the two.
    """

    sessions: int
    # None when the caller asked for the cheap form (ticket 44b): the sub-agent
    # figure needs the archive TREE until ticket 44d indexes sub-agents in the
    # catalog, and `ccw doctor` no longer walks the tree at SessionStart.
    subagents: int | None
    source: Path
    archive_root: Path | None
    # How many of `extra_sources` were counted beside `source`.
    more: int = 0

    @property
    def where(self) -> str:
        """The folders counted, as every line that gives the figure names them."""
        return f"{self.source}" + (f" and {self.more} more folder(s)" if self.more else "")


def cataloged_session_uuids(root: Path) -> set[str]:
    """Every session uuid the catalog holds a row for, read-only (ticket 44b).

    THE CHEAP TWIN of `archived_session_uuids` above, and the one `ccw doctor`
    uses: one local SQLite query instead of a two-level listing of the whole
    archive tree, which is 31k `stat` calls on this machine and minutes over a
    network share. On real data the two sets were the same (31,112 = 31,112,
    0 either way, measured 2026-09-28); where they ever differ, the desync
    check's 25-folder verify is what catches a row whose folder is gone.

    Opened `mode=ro` so a missing catalog is an empty set, never a created
    file (doctor's own read-only-by-construction rule).
    """
    path = root / "catalog.sqlite"
    if not path.is_file():
        return set()
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        return set()
    try:
        rows = cast(
            list[tuple[str]],
            conn.execute(
                "SELECT DISTINCT session_uuid FROM session WHERE session_uuid IS NOT NULL"
            ).fetchall(),
        )
    except sqlite3.Error:
        return set()
    finally:
        conn.close()
    return {row[0] for row in rows}


def _folders_by_session(archive_root: Path, wanted: set[str]) -> list[Path]:
    """The archive folders of these sessions, from one listing of each label folder."""
    found: list[Path] = []
    for label_dir in archive_root.iterdir():
        if not label_dir.is_dir() or label_dir.name in build.RESERVED_LABELS:
            continue
        with os.scandir(label_dir) as entries:
            found.extend(Path(e.path) for e in entries if e.name.rpartition("_")[2] in wanted)
    return found


def _agent_ids_in(folder: Path) -> set[str]:
    """The sub-agent ids filed in one folder, from their folder names alone."""
    try:
        with os.scandir(folder) as entries:
            return {e.name.partition("_")[2] for e in entries if e.is_dir()}
    except (FileNotFoundError, NotADirectoryError):
        return set()


def _unfiled_subagents(config: Config, archive_root: Path, paths: Sequence[Path]) -> int:
    """How many of these sub-agent transcripts have no folder in the archive.

    The sweep's own note answers for most, from the local disk; only the sessions of
    the rest are looked up on the archive. Listing the sub-agents of every session
    there took over 4 minutes on a network share (#8545). A sub-agent whose parent
    was never archived is filed under `_orphaned-subagents/`, and counts as filed
    (#8576).
    """
    agent_of = {path: path.name[: -len(_JSONL_SUFFIX)].split("-", 1)[1] for path in paths}
    known = filed.FiledSubagents(config.root, archive_root).agent_ids()
    rest = {path: agent for path, agent in agent_of.items() if agent not in known}
    if not rest or not archive_root.is_dir():
        return len(rest)
    parents = {part for path in rest for part in path.parts if _UUID_RE.match(part)}
    folders = [one / "subagents" for one in _folders_by_session(archive_root, parents)]
    orphans = archive_root / "_orphaned-subagents"
    if orphans.is_dir():
        folders.extend(one for one in orphans.iterdir() if one.is_dir())
    there: set[str] = set()
    for read in parallel.map_reads(_agent_ids_in, folders):
        there |= read.get()
    return sum(1 for agent in rest.values() if agent not in there)


def uncaptured_gap(
    config: Config,
    source: Path | None = None,
    *,
    subagents: bool = True,
    more: Sequence[Path] | None = None,
) -> UncapturedGap:
    """Sessions and sub-agents in the source tree with no archive folder.

    With no `source` this covers every folder a plain `ccw sweep` walks: the default one
    and each of `extra_sources` (#1709). `more` names those others for a caller that has
    its own `source` for the first.

    TICKET 44b: the SESSION figure comes from the catalog (`cataloged_session_uuids`),
    not from a walk, in both `ccw status` and `ccw doctor` -- one instrument for one
    figure (R9). The SUB-AGENT figure still needs the tree, so it is computed only
    when `subagents` is true (`ccw status`); doctor passes false and reports None,
    because that walk alone was 67k filesystem calls per SessionStart on this
    machine and sub-agents are not in the catalog until ticket 44d.

    THE FIGURE THIS EXISTS FOR: on 2026-08-03 the warehouse held 13,836 sessions
    while the source tree held 1,857 the archive had never seen, and nothing in
    `ccw` could say so. It was computed by throwaway script three times that day.

    BY UUID, deliberately, and the cost is the reason. A source transcript is
    `<uuid>.jsonl`; an archive folder is `<stamp>_<uuid>`. This is a set
    difference over names: no file is opened and nothing is hashed, so `status`
    stays cheap enough to run constantly. Sub-agents are counted separately
    because they are not sessions (ruling (a) as amended by ticket 21) and
    because there were 1,420 of them outstanding against 437 sessions, so one
    combined number would have hidden the larger half.

    THE BLIND SPOT, stated rather than discovered later: Claude Code sometimes
    writes `<uuid>.orphaned-<n>-<hash>.jsonl`, whose stem is not a bare UUID, so
    it reads as uncaptured even when its payload is archived. Over-reporting is
    the safe direction; `ccw doctor` can afford the exact answer.

    Reads only directory entries. Nothing is created, including the archive root
    itself if it does not exist (F9).
    """
    walk_root = source if source is not None else Path.home() / ".claude" / "projects"
    if more is None:
        more = config.extra_sources if source is None else ()
    if config.archive_root is None:
        return UncapturedGap(0, 0 if subagents else None, walk_root, None)
    archived = cataloged_session_uuids(config.root)
    # The session / sub-agent split comes from sweep, which owns the source-tree
    # walk and is the one module the F4 fence exempts from filtering on the
    # `agent-` prefix. Re-deriving it here would both duplicate the walk (R9) and
    # put a filename-shaped identity check in a module that has no business
    # holding one.
    session_paths, subagent_paths = sweep.source_transcripts(walk_root)
    for other in more:
        its_sessions, its_subagents = sweep.source_transcripts(other)
        session_paths = [*session_paths, *its_sessions]
        subagent_paths = [*subagent_paths, *its_subagents]
    sessions = sum(
        1
        for path in session_paths
        if _UUID_RE.match(path.name[: -len(_JSONL_SUFFIX)])
        and path.name[: -len(_JSONL_SUFFIX)] not in archived
    )
    outstanding = (
        _unfiled_subagents(config, config.archive_root, subagent_paths) if subagents else None
    )
    return UncapturedGap(sessions, outstanding, walk_root, config.archive_root, len(more))


def gap_line(gap: UncapturedGap) -> str:
    """One line an operator can read at a glance, in `status` and in `doctor`.

    `Uncaptured: <N> session` is a PUBLIC SURFACE: `ccw-freshness-check.py`
    reads the figure out of it with a regex. Nothing may go between the word
    and the number (`tests/test_doctor_external_contract.py`).
    """
    if gap.archive_root is None:
        return "Uncaptured: (no archive configured; set archive_root to track this)"
    if gap.subagents is None:
        return (
            f"Uncaptured: {gap.sessions} session(s) in {gap.where}"
            " with no catalog row (sub-agents: ccw status)"
        )
    return (
        f"Uncaptured: {gap.sessions} session(s), {gap.subagents} sub-agent(s)"
        f" in {gap.where} with no archive folder"
    )


@dataclass(frozen=True)
class SidecarGap:
    """What is sitting beside the transcripts that nothing has copied.

    Two INDEPENDENT figures, kept apart because they have different owners.
    `notices` counts archive folders whose `sidecars.json` names something
    unarchived - a name the product does not know about yet, which is a job for
    whoever adds a copier. `stranded` counts source dirs with no transcript
    beside them, which is a property of `~/.claude`'s own layout and is expected
    to sit at a small non-zero number forever. One combined figure would hide the
    first behind the second.
    """

    notices: int
    stranded: int
    first: str | None
    strangers: tuple[str, ...]
    archive_root: Path | None


def sidecar_gap(config: Config, source: Path | None = None) -> SidecarGap:
    """Count what nothing is copying, across the WHOLE corpus (ticket 38).

    CORPUS-WIDE, not a recency sample, and that is the whole point. `doctor`'s
    desync check looks at the 25 most recently captured folders because it
    re-hashes each one; this opens `sidecars.json` and nothing else, so it can
    afford to ask every folder. The failure it exists to catch was four months
    old before anyone noticed, and a check that only looks at recent sessions
    could not have found it and would not find the next one either.

    NEVER HASHES and never opens a payload (F5/R6). One `stat` plus, for the few
    folders that have one, one small JSON read.
    """
    walk_root = source if source is not None else Path.home() / ".claude" / "projects"
    strangers: list[str] = []
    stranded = 0
    for project_dir in sweep.project_dirs(walk_root):
        strangers.extend(sidecars.scan_project_dir(project_dir))
        stranded += len(sidecars.stranded_dirs(project_dir))
    if config.archive_root is None or not config.archive_root.is_dir():
        return SidecarGap(0, stranded, None, tuple(sorted(strangers)), config.archive_root)

    from cc_warehouse import archive

    notices = 0
    first: str | None = None
    # Read in a bounded pool (ticket 46, W-20260929-A91), answers in walk order,
    # so `first` is the same folder the serial walk named.
    folders = list(archive.walk_folders(config.archive_root))
    for folder, read in zip(
        folders, parallel.map_reads(archive.read_sidecar_notice, folders), strict=True
    ):
        body = read.get()
        if body is None:
            continue
        named = [
            str(name)
            for key in ("unarchived", "unknown_inside_subagents", "refused")
            for name in cast(list[object], body.get(key) or [])
        ]
        if not named:
            continue
        notices += 1
        if first is None:
            first = f"{folder.parent.name}/{folder.name}: {_some(named)}"
    return SidecarGap(notices, stranded, first, tuple(sorted(strangers)), config.archive_root)


# Names shown on the sidecars line before "and N more": one a file made it
# 1,420,185 characters long on 17 Dec 2026 (#11539).
_NAMES_SHOWN = 5


def _some(names: Sequence[str]) -> str:
    more = len(names) - _NAMES_SHOWN
    shown = ", ".join(names[:_NAMES_SHOWN])
    return f"{shown} and {more} more" if more > 0 else shown


def sidecar_line(gap: SidecarGap) -> str:
    """One line an operator can read at a glance, in `status` and in `doctor`.

    It NAMES the first offender rather than only counting, because a count alone
    cannot be acted on: the operator would have to run a second command to find
    out where to look, and a signal that costs a follow-up command does not get
    followed up.
    """
    head = f"{gap.notices} folder(s) with unarchived siblings"
    if gap.first is not None:
        head += f", e.g. {gap.first}"
    line = f"{head}; {gap.stranded} sidecar dir(s) without a transcript"
    if gap.strangers:
        line += f"; project-level: {_some(gap.strangers)}"
    return line


@dataclass(frozen=True)
class PasteGap:
    """Corpus-wide, at-rest coverage of `prompts.jsonl` (39d) and referenced
    paste-cache files (39e) - ticket 39f.

    COMPLEMENTARY TO `SidecarGap`, not a duplicate: that dataclass counts
    unarchived siblings a copier does not know about yet. This one counts what
    the archive already HAS, corpus-wide, which is a different and useful
    question on its own - it says nothing about whether a hash was missing or
    refused on any particular run (39e's sweep report already answers that,
    transiently, per run).
    """

    sessions_with_prompts: int
    sessions_total: int
    sessions_with_pastes: int
    archive_root: Path | None


def paste_gap(config: Config) -> PasteGap:
    """Count `prompts.jsonl`/`pastes` coverage across the WHOLE archive (39f).

    NEVER HASHES and never opens a transcript payload (F5/R6), same posture as
    `sidecar_gap`: one small `manifest.json` read per archived session folder,
    nothing more. A folder with no manifest yet (mid-render) or a manifest that
    fails to parse is simply not counted, same "any doubt reads as absent"
    posture `archive.read_sidecar_notice` already uses.
    """
    if config.archive_root is None or not config.archive_root.is_dir():
        return PasteGap(0, 0, 0, config.archive_root)

    from cc_warehouse import archive

    sessions_total = 0
    with_prompts = 0
    with_pastes = 0
    folders = list(archive.walk_folders(config.archive_root))
    for read in parallel.map_reads(_read_manifest, folders):
        body = read.get()
        if not isinstance(body, dict):
            continue
        sessions_total += 1
        typed = cast(dict[str, object], body)
        prompts = typed.get("prompts")
        if isinstance(prompts, dict) and cast(dict[str, object], prompts).get("present") is True:
            with_prompts += 1
        pastes = typed.get("pastes")
        if isinstance(pastes, list) and pastes:
            with_pastes += 1
    return PasteGap(with_prompts, sessions_total, with_pastes, config.archive_root)


def _read_manifest(folder: Path) -> object:
    """One folder's parsed `manifest.json`, or None on any doubt (missing,
    unreadable, not JSON). `paste_gap` maps it over the archive in a bounded
    pool (ticket 46)."""
    try:
        return json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def paste_line(gap: PasteGap) -> str:
    """One line an operator can read at a glance, in `status` and in `doctor`."""
    if gap.archive_root is None:
        return "Prompts: (no archive configured; set archive_root to track this)"
    return (
        f"Prompts: {gap.sessions_with_prompts}/{gap.sessions_total} session(s) have"
        f" prompts.jsonl, {gap.sessions_with_pastes} reference paste-cache files"
    )


@dataclass(frozen=True)
class Coverage:
    """The two corpus-wide coverage figures as the last `ccw sweep` measured them
    (ticket 44b). `at` is when the sweep wrote them, so a reader can tell a
    stale measurement from a clean one."""

    at: str
    sidecars: SidecarGap
    prompts: PasteGap
    # Sub-agents with no archive folder (#8545); None in a record written before
    # the sweep measured it.
    subagents: int | None = None


def coverage_path(config: Config) -> Path:
    return config.root / "logs" / COVERAGE_NAME


def write_coverage(config: Config, source: Path | None = None) -> Path:
    """Measure both corpus-wide figures and record them (sweep's job, ticket 44b).

    THE WALK LIVES HERE NOW, not in doctor. Ticket 38 ruling (e) made the
    `sidecars` figure corpus-wide on purpose: the failure it exists for was four
    months old before anyone noticed, and a recency sample could not have found
    it. That intent is kept; what moved is WHEN the tree is read. The daily sweep
    already lists every folder, so it pays for this pass; `ccw doctor`, which
    runs at every SessionStart against a 55 s hook budget, reads the result.
    Written tmp + `os.replace` (R2) under the warehouse root, never the archive.
    """
    sidecar = sidecar_gap(config, source)
    paste = paste_gap(config)
    subagents = uncaptured_gap(config, source).subagents
    body = {
        "schema": _COVERAGE_SCHEMA,
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "sidecars": {
            "notices": sidecar.notices,
            "stranded": sidecar.stranded,
            "first": sidecar.first,
            "strangers": list(sidecar.strangers),
        },
        "prompts": {
            "sessions_with_prompts": paste.sessions_with_prompts,
            "sessions_total": paste.sessions_total,
            "sessions_with_pastes": paste.sessions_with_pastes,
        },
        "subagents_uncaptured": subagents,
    }
    path = coverage_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    store.atomic_write(path, (json.dumps(body, indent=2) + "\n").encode("utf-8"))
    return path


def read_coverage(config: Config) -> Coverage | None:
    """The last sweep's figures, or None when no sweep has written them yet or
    the file is unreadable. Any doubt reads as absent; doctor says so rather
    than guessing (the same posture as `archive.read_sidecar_notice`)."""
    try:
        body = json.loads(coverage_path(config).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(body, dict):
        return None
    typed = cast(dict[str, object], body)
    at = typed.get("at")
    side = typed.get("sidecars")
    paste = typed.get("prompts")
    if not isinstance(at, str) or not isinstance(side, dict) or not isinstance(paste, dict):
        return None
    side_t = cast(dict[str, object], side)
    paste_t = cast(dict[str, object], paste)
    try:
        first = side_t.get("first")
        strangers = cast(list[object], side_t.get("strangers") or [])
        sidecars_gap = SidecarGap(
            int(cast(int, side_t.get("notices", 0))),
            int(cast(int, side_t.get("stranded", 0))),
            first if isinstance(first, str) else None,
            tuple(str(s) for s in strangers),
            config.archive_root,
        )
        prompts_gap = PasteGap(
            int(cast(int, paste_t.get("sessions_with_prompts", 0))),
            int(cast(int, paste_t.get("sessions_total", 0))),
            int(cast(int, paste_t.get("sessions_with_pastes", 0))),
            config.archive_root,
        )
    except (TypeError, ValueError):
        return None
    subagents = typed.get("subagents_uncaptured")
    return Coverage(
        at, sidecars_gap, prompts_gap, subagents if isinstance(subagents, int) else None
    )


def _recent_errors(config: Config, limit: int) -> list[tuple[str, str | None, str]]:
    """Last `limit` error records from logs/capture.jsonl, newest first.

    DESIGN section 7's `ccw status` contract reads "catalog + log": every capture.jsonl
    writer shares the same six core fields (`notify.append_log`; some records, such as
    `repair-summary`, carry more), and an error record always
    carries `status: "error"` there, whichever of the several call sites wrote it
    (unreadable transcript, lock unavailable, a post-archive-write stage failure, a
    build/repair failure, ...). `catalog.record_event` is never called with
    action="error" anywhere in this codebase (ticket 42 Finding B), so a query against
    the catalog's `capture_event` table read permanently empty regardless of what was
    actually failing; this reads the log file capture.jsonl writers already use, the same
    JSON-lines parsing `doctor._companions_stalled` already does for a different check. A
    missing file or an unparsable line is not an error condition for `status` (R5): it
    reads as no errors, never a crash."""
    try:
        text = (config.root / "logs" / "capture.jsonl").read_text(encoding="utf-8")
    except OSError:
        return []
    rows: list[tuple[str, str | None, str]] = []
    for line in text.splitlines():
        try:
            record = cast("dict[str, object]", json.loads(line))
        except (json.JSONDecodeError, ValueError):
            continue
        if record.get("status") != "error":
            continue
        at = record.get("at")
        session = record.get("session")
        message = record.get("message")
        rows.append(
            (
                at if isinstance(at, str) else "(unknown time)",
                session if isinstance(session, str) else None,
                message if isinstance(message, str) else "(no detail)",
            )
        )
    return rows[-limit:][::-1]


def status_text(config: Config) -> str:
    """Human summary: recent captures, session count, stored size, recent errors.

    The session count and the SUM of size_bytes come from the catalog's session table.
    The recent errors come from logs/capture.jsonl (`_recent_errors`), per DESIGN section
    7's "catalog + log" contract. No object under objects/ is opened and the verify walk
    is not run (R6/F5). No file mtime reaches the output (R12): captured_at is the
    catalog's own capture time, not a filesystem stamp."""
    conn = catalog.open_catalog(config.root)
    try:
        session_total = cast(
            tuple[int], conn.execute("SELECT COUNT(*) FROM session").fetchone()
        )[0]
        stored_bytes = cast(
            tuple[int],
            conn.execute("SELECT COALESCE(SUM(size_bytes), 0) FROM session").fetchone(),
        )[0]
    finally:
        conn.close()
    error_rows = _recent_errors(config, _ERROR_LIMIT)
    recent = recent_sessions(config, limit=_RECENT_LIMIT)
    lines = [f"cc-warehouse: {session_total} session(s), {stored_bytes} byte(s) stored"]
    # DESIGN 7, status row amended 2026-08-03: the catalog cannot see a session
    # that was never captured, so a hook that never ran leaves no trace here. The
    # gap is the only figure that distinguishes "nothing to do" from "nothing is
    # working", which is exactly the confusion that let ten days pass unnoticed.
    #
    # #8545: the three corpus-wide figures come from the last sweep's own record,
    # each with its age, as `ccw doctor` has done since ticket 44b; walking a
    # 39k-folder archive over a share here took over 10 minutes. Only a warehouse
    # no sweep has measured yet is walked now.
    coverage = read_coverage(config) if config.archive_root is not None else None
    if coverage is not None:
        gap_now = uncaptured_gap(config, subagents=False)
        agents = (
            "sub-agents not measured yet"
            if coverage.subagents is None
            else f"{coverage.subagents} sub-agent(s) with no archive folder"
        )
        lines.append(
            f"Uncaptured: {gap_now.sessions} session(s) in {gap_now.where} with no"
            f" catalog row; {agents} (as of {coverage.at})"
        )
    else:
        lines.append(gap_line(uncaptured_gap(config)))
    # Ticket 38: the second thing the catalog cannot see. A session can be
    # captured, rendered and verified while a directory of its tool output sits
    # beside it in ~/.claude that nothing has ever copied.
    gap = coverage.sidecars if coverage is not None else sidecar_gap(config)
    age = f" (as of {coverage.at})" if coverage is not None else ""
    lines.append(
        f"Sidecars: {gap.notices} unarchived, {gap.stranded} without transcript{age}"
    )
    # Ticket 39f: corpus-wide, at-rest coverage of prompts.jsonl and referenced
    # paste-cache files, complementary to the Sidecars line just above.
    pastes = coverage.prompts if coverage is not None else paste_gap(config)
    lines.append(f"{paste_line(pastes)}{age}")
    lines.append("Recent captures:")
    if recent:
        for listing in recent:
            label = listing.label or "(no project)"
            summary = listing.summary or "(no summary)"
            lines.append(f"  {listing.short}  {label}  {summary}")
    else:
        lines.append("  (none)")
    lines.append("Recent errors:")
    if error_rows:
        for at, session, message in error_rows:
            which = (session or "")[:12] or "(no session)"
            lines.append(f"  {at}  {which}  {message}")
    else:
        lines.append("  (none)")
    return "\n".join(lines)


def verify(config: Config) -> BatchReport:
    """Wrap store.verify_walk and cross-check the catalog against the objects both ways.

    store.verify_walk re-hashes each stored object against its address (the one hashing
    implementation, R9/F8): a digest mismatch is a corrupted object, an object that could
    not be read is an unreadable object, and a walk result that hashes cleanly but whose
    digest has no catalog row is an orphan (reported, left in place, R4; sweep re-adopts
    it). The reverse direction the walk cannot see, a catalog row whose object is absent,
    is a missing object, found by asking the store whether each catalog hash exists. A
    catalog row whose hash is NULL or not a sha256 digest is itself reported (as malformed)
    and skipped, never handed to the store, so a poisoned row cannot crash the walk or
    suppress the genuine findings (R5/F7). The catalog hash set is fetched once, one SELECT
    rather than a per-object scan (R6/F5). This function only reads and reports; it writes
    and removes nothing in the store (R4)."""
    root = config.root
    conn = catalog.open_catalog(root)
    try:
        hash_rows = cast(
            list[tuple[str | None]],
            conn.execute("SELECT hash FROM session").fetchall(),
        )
    finally:
        conn.close()
    catalog_hashes = {row[0] for row in hash_rows}
    outcomes: list[ItemOutcome] = []
    for result in store.verify_walk(root):
        if not result.ok:
            if result.actual_sha256 == "":
                outcomes.append(
                    ItemOutcome(
                        item=result.expected_sha256[:12],
                        action="unreadable",
                        detail="stored object is unreadable",
                    )
                )
            else:
                outcomes.append(
                    ItemOutcome(
                        item=result.expected_sha256[:12],
                        action="corrupted",
                        detail="stored object does not match its content address",
                    )
                )
        elif result.expected_sha256 not in catalog_hashes:
            outcomes.append(
                ItemOutcome(
                    item=result.expected_sha256[:12],
                    action="orphan",
                    detail="stored object has no catalog row; sweep re-adopts it",
                )
            )
    for digest in sorted(catalog_hashes, key=lambda h: (h is None, h or "")):
        if digest is None or not store.is_sha256_hex(digest):
            outcomes.append(
                ItemOutcome(
                    item="<null>" if digest is None else digest[:12],
                    action="malformed",
                    detail="catalog row has a malformed hash",
                )
            )
            continue
        if not store.has(root, digest):
            outcomes.append(
                ItemOutcome(
                    item=digest[:12],
                    action="missing",
                    detail="catalog row has no stored object",
                )
            )
    return BatchReport(tuple(outcomes))
