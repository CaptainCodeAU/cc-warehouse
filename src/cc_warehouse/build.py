"""Projection build/rebuild orchestration (slice 8).

With share.py, the ONLY module sanctioned to delete files, and only inside the
projections directory (DESIGN R4): superseded-version dirs and label-rename moves.

One dir-path function (projection_dir) and one projection-writing routine
(write_projection) serve build (per session), `ccw render --session`, and
`ccw render <path>` alike, so there is a single projection implementation, not
three (R9/F8). Selection reads the catalog only, never a raw payload scan (R6);
projection dir names carry the payload-internal date, never a file mtime (R12).
"""

import json
import shutil
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cc_warehouse import catalog, parallel, render, store
from cc_warehouse.config import Config
from cc_warehouse.reports import BatchReport, ItemOutcome, describe_failure

if TYPE_CHECKING:
    from cc_warehouse import archive

# The five files a projection dir holds (DESIGN section 1/6). The manifest is
# serialized deterministically so an unchanged session re-projects to the same
# bytes and the incremental compare skips it (mtime-stable).
_TRANSCRIPT_FULL = "transcript.md"
_TRANSCRIPT_COMPACT = "transcript.compact.md"
_CONVERSATION_FULL = "conversation.html"
_CONVERSATION_COMPACT = "conversation.compact.html"
_MANIFEST = "manifest.json"


@dataclass(frozen=True)
class _Head:
    """One session to project: the latest version of its uuid, plus its label."""

    hash: str
    short: str
    label: str
    first_ts: str | None
    slug: str | None
    # Carried since slice 19l so every consumer can locate this session's
    # archive folder without a second query per head. The alternative was an
    # N+1 lookup in three modules.
    #
    # NO DEFAULT, deliberately. It had one for exactly one slice, and in that
    # slice `head_for_short` selected the column and forgot to pass it - so
    # `ccw render --session` looked for the wrong archive filename, missed, and
    # fell back to the vault. Silently, and correctly, right up until the vault
    # would have been deleted. A required field turns that into a TypeError at
    # the construction site.
    session_uuid: str | None


def render_options(config: Config) -> render.RenderOptions:
    """The RenderOptions every emitter uses, from the personal render config keys
    (the Group-A content toggles land here from config + flags, DESIGN section 8).

    The `_compact` half is the per-variant matrix (DESIGN 15, 2026-08-01): the
    same five content classes for the compact variant, defaulting OFF. The
    chrome half is block 2: page-level initial states, variant-agnostic."""
    return render.RenderOptions(
        reminders_full=config.render_reminders_full,
        reminders_compact=config.render_reminders_compact,
        breadcrumbs=config.render_breadcrumbs,
        subagents=config.render_subagents,
        attachments=config.render_attachments,
        commands=config.render_commands,
        extras=config.render_extras,
        toolresult_diff=config.render_tool_output,
        subagents_compact=config.render_subagents_compact,
        attachments_compact=config.render_attachments_compact,
        commands_compact=config.render_commands_compact,
        extras_compact=config.render_extras_compact,
        tool_output_compact=config.render_tool_output_compact,
        html_width=config.render_html_width,
        html_font=config.render_html_font,
        html_turns=config.render_html_turns,
        details=config.render_details,
        html_dates=config.render_html_dates,
        thinking_withheld=config.render_thinking_withheld,
        tool_output_max_chars=config.render_tool_output_max_chars,
    )


def component(value: str | None) -> str:
    """Public alias of the path-segment sanitizer.

    archive.py needs the SAME label-to-folder mapping `archive_dir` uses when it
    writes a project's sidecar, and a second copy of the sanitizing rules would
    be the F8 class: two implementations of one truth, drifting apart the first
    time either is touched.
    """
    return _component(value)


def _component(value: str | None) -> str:
    """A single safe path segment for a projection dir name.

    A path separator, a NUL, or a leading/trailing dot is neutralized so a label
    or slug can never escape projections/ or spill across a directory boundary;
    the catalog, not the dir name, remains the source of every mapping (F4).
    """
    if not value:
        return ""
    cleaned = value.replace("/", "-").replace("\\", "-").replace("\x00", "")
    return cleaned.strip().strip(".")


def projection_dir(
    projections: Path, label: str, first_ts: str | None, slug: str | None, short: str
) -> Path:
    """projections/<label>/<YYYY-MM-DD>_<slug>_s-<short>/.

    date is the payload-internal first timestamp (R12, never a file mtime); a
    missing slug or date falls back to a stable placeholder rather than crashing.
    """
    date = (first_ts or "")[:10] or "undated"
    slug_part = _component(slug) or "session"
    label_part = _component(label) or "_unlabeled"
    return projections / label_part / f"{date}_{slug_part}_s-{short}"


# Names the flattened archive root cannot give to a project folder. `projections/`
# is dropped by the archive-first layout, so project folders sit at the warehouse
# root beside these two (DESIGN 15, 2026-08-02).
#
# The literals are repeated here rather than imported from `archive`, which
# imports THIS module; `archive.ORPHAN_LABEL`, `archive.NOT_SESSIONS_LABEL` and
# `archive.ROOT_MARKER` are the names, and a test asserts each is a member so the
# two cannot drift.
#
# `_archive-root.json` (ticket 44a) is a FILE, and every walker already skips
# non-directories, but a walker that skipped it only for being a file would read
# a directory of that name as a project label. The reserved set holds on its own.
#
# `projections`, `objects` and `logs` (W-20260929-A101) name the warehouse's own
# directories. An archive may no longer overlap the warehouse (config
# `layout_problem`), and these stay reserved anyway so that no project label can
# ever coincide with the one directory `ccw build` prunes.
RESERVED_LABELS = frozenset(
    {
        "locks",
        "catalog.sqlite",
        "_orphaned-subagents",
        "_not-sessions",
        "_archive-root.json",
        "projections",
        "objects",
        "logs",
    }
)

# Names reserved one level DOWN, inside a label folder (2026-11-02). Every
# plain folder there is read as a session folder, so the project's memory copy
# carries an underscore name and every walker skips it. archive.py owns the
# writer; the names live here because build is the module every walker imports.
RESERVED_IN_LABEL = frozenset({"_memory", "_memory-history"})

_UNDATED = "undated"


def archive_folder_name(
    first_ts: str | None,
    session_uuid: str | None,
    timezone: str,
    *,
    fallback_stem: str,
) -> str:
    """`<YYYYMMDD-HHMMSS><offset>_<uuid>` for one session (DESIGN 15, 2026-08-02).

    Local wall time in a zone PINNED IN CONFIG, never read from the machine
    clock: converting a fixed UTC instant to a NAMED zone is deterministic, so
    the same session yields the same folder name on any machine forever, which
    reading `TZ` would not. That determinism is what makes the migration
    idempotent, because the name is then a pure function of the payload's own
    contents plus one config value.

    The OFFSET is carried because zones move (Melbourne is +1100 AEDT and +1000
    AEST), and without it a folder name is ambiguous once the tooling that
    produced it is gone. Keyed on the session START (R12, payload-internal, never
    a file mtime) because a start-keyed name is IMMUTABLE: an end-keyed one is
    only final when the session is truly dead, so a session already backed up
    could sprout a second folder later.

    No slug: measured at 13,549 of 13,836 sessions (97.9%) having none, so it
    cost length and delivered nothing.
    """
    stamp = _local_stamp(first_ts, timezone)
    return f"{stamp}_{session_uuid or fallback_stem}"


def session_stem(session_uuid: str | None, short: str) -> str:
    """The one name a session's archive folder and JSONL are keyed by (R9).

    The payload's uuid when it has one; `session-<short>` when it does not (a
    `claude -p` stream-json transcript carries no `sessionId`). Writers and
    readers both call this, because they used to spell it separately: the
    writers fell back to a bare `session` and the readers to `session-<short>`,
    so with the vault retired every uuid-less session was written to one folder
    and looked for in another (W-20261001-A56). A bare `session` also put every
    uuid-less session in a label that started in the same second into ONE
    folder, and every uuid-less session anywhere under ONE session lock.
    """
    return session_uuid or f"{_UUIDLESS_STEM_PREFIX}{short}"


_UUIDLESS_STEM_PREFIX = "session-"


def short_from_stem(stem: str) -> str | None:
    """The short a uuid-less folder's stem names, or None for a uuid stem.

    The inverse of `session_stem` for the uuid-less case, so a reader holding only
    a folder name (`ccw repair`) resolves it the way the writer named it
    (W-20261011-A02). A uuid never starts with `session-`."""
    if stem.startswith(_UUIDLESS_STEM_PREFIX):
        return stem[len(_UUIDLESS_STEM_PREFIX) :]
    return None


def _local_stamp(first_ts: str | None, timezone: str) -> str:
    """`YYYYMMDD-HHMMSS±HHMM` in the pinned zone, or `undated`.

    A missing or unparseable stamp degrades to a stable placeholder rather than
    raising (R5): a migration that dies on one malformed timestamp abandons the
    other 13,835 sessions, and 9 real payloads carry no timestamp at all.
    """
    if not first_ts:
        return _UNDATED
    try:
        moment = datetime.fromisoformat(first_ts.replace("Z", "+00:00"))
        zone = ZoneInfo(timezone)
    except (ValueError, ZoneInfoNotFoundError):
        return _UNDATED
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    local = moment.astimezone(zone)
    return local.strftime("%Y%m%d-%H%M%S%z")


def subagent_folder_name(first_ts: str | None, agent_id: str, timezone: str) -> str:
    """`<YYYYMMDD-HHMMSS><offset>_<agentId>` for one sub-agent (ticket 21b).

    The SAME shape and the same rules as a session folder, one level down:
    start-keyed so the name never moves, rendered in the config-pinned zone so it
    is identical on any machine, and suffixed with the agentId so `ls
    subagents/` reads in the order the agents ran and each is greppable back to
    the `started` / `result` lines in the parent transcript.

    One naming implementation for both (R9): this shares _local_stamp with
    archive_folder_name, so a change to how the archive spells time cannot make
    sessions and their sub-agents disagree.
    """
    return f"{_local_stamp(first_ts, timezone)}_{agent_id}"


def archive_dir(
    root: Path,
    label: str,
    first_ts: str | None,
    session_uuid: str | None,
    timezone: str,
    *,
    fallback_stem: str,
) -> Path:
    """`<root>/<label>/<name>/`, the one directory-naming function (R9).

    `ccw share` calls this too, so a shared bundle looks exactly like the archive
    it came from. A reserved or unsafe label is neutralized rather than refused,
    because refusing would drop a real session on the floor over a folder name.
    """
    part = _component(label) or "_unlabeled"
    if part in RESERVED_LABELS:
        part = f"_{part}"
    name = archive_folder_name(first_ts, session_uuid, timezone, fallback_stem=fallback_stem)
    return root / part / name


def iter_projection_files(
    data: bytes, options: render.RenderOptions
) -> Iterator[tuple[str, bytes]]:
    """The five projection payloads, ONE AT A TIME (R9: the single assembly).

    Streams rather than returning a dict, and the reason is measured. The dict
    version held four large strings AND their four encoded copies at once, so a
    100 MB session peaked at 8.2 GB of traced heap - 78x the payload, against
    9x for the render path alone. The real 114 MB object survived the 2026-08-02
    migration on a machine with enough RAM, which is luck rather than design;
    nothing had ever pinned the archive write path's cost, so nothing noticed.

    Each payload is released before the next is built. The emitters return their
    full and compact variants in pairs, so two documents is the floor without
    changing them, and that is where this stops.

    `manifest.json` is yielded LAST, and this is now a load-bearing invariant
    (ticket 30), not incidental ordering: `archive.folder_is_current` trusts an
    on-disk manifest to mean "every file beside it reflects this exact payload".
    An interrupted write (kill, crash, sleep) under this order can only ever
    leave fresh pages beside a STALE manifest, which fails the trust check and
    forces a rebuild - never the reverse. Reordering these yields would silently
    break that safety with no test failing at the reorder site; the ordering
    itself is pinned by `test_manifest_is_yielded_last` in
    `tests/test_archive_incremental.py`.
    """
    # render_markdown/render_html return UTF-8 bytes directly (ticket 28.9, Fix
    # A) -- no intermediate str to encode-then-del here any more.
    full_md, compact_md = render.render_markdown(data, options)
    yield _TRANSCRIPT_FULL, full_md
    del full_md
    yield _TRANSCRIPT_COMPACT, compact_md
    del compact_md

    full_html, compact_html = render.render_html(data, options)
    yield _CONVERSATION_FULL, full_html
    del full_html
    yield _CONVERSATION_COMPACT, compact_html
    del compact_html

    manifest = render.build_manifest(data, options)
    yield _MANIFEST, json.dumps(manifest, sort_keys=True, indent=2).encode("utf-8") + b"\n"


def _write_if_changed(path: Path, data: bytes, *, force: bool) -> None:
    """Write via the store's sanctioned writer, skipping when the target already
    holds the same bytes so an unchanged file stays mtime-stable (incremental).

    The compare reads the full file bytes, never a size or mtime proxy (F1). A
    force pass always writes.
    """
    if force:
        store.atomic_write(path, data)
    else:
        store.write_if_changed(path, data)


def write_projection(
    directory: Path, data: bytes, options: render.RenderOptions, *, force: bool
) -> None:
    """Render the 4 files + manifest for one payload into `directory`.

    Reused verbatim by build (per session), `ccw render --session`, and ad-hoc
    `ccw render <path>`. Each file goes through the store writer; without force,
    a file whose current bytes already match is left untouched (incremental).
    """
    directory.mkdir(parents=True, exist_ok=True)
    for name, payload in iter_projection_files(data, options):
        _write_if_changed(directory / name, payload, force=force)


#  A head is the row whose PAYLOAD is the most recent for its session_uuid - the same
#  question `catalog.latest_version` already answers when it picks a new row's
#  `supersedes` target (R12: content time, never insertion order). It is NOT "the row
#  no other row supersedes": `add_session` always points a new row's `supersedes` at
#  whatever was previously latest, so that predicate picks the newest INSERT regardless
#  of its own last_ts - a late-imported or out-of-order truncated capture could become
#  head over a fuller, chronologically-later one (ticket 29 mechanism 1, fixed here).
#  ROW_NUMBER ranks each session_uuid's rows by the same COALESCE(last_ts, captured_at)
#  DESC, captured_at DESC, rowid DESC order latest_version uses, so the two functions
#  agree on "latest" (R9). PARTITION BY COALESCE(session_uuid, 'row-' || rowid) keeps a
#  NULL-uuid row in a singleton partition of its own, matching the old predicate's
#  behaviour: a row with no session_uuid never supersedes anything, so it was always
#  its own head.
#
#  WITH NO VAULT, A HEAD IS CHOSEN AMONG THE ROWS WHOSE BYTES ARE STORED (#11437;
#  ruling: the principal, 17 Dec 2026, option A). `keep_objects = false` leaves the
#  archive as the only holder, and it holds ONE payload per folder: every JSONL writer
#  replaces only with a strictly larger one (`archive._replace_if_larger`,
#  `archive.write_session_folder`), so the stored row is the folder's largest, the
#  first captured on a tie. `displaced` marks every other row, from the catalog alone,
#  with no read of the share; the partition is the folder `archive_dir` names (label,
#  start to the second, uuid). Size here orders payloads already known to differ (R1 as amended).
#  Without this, a transcript trimmed in place (same last_ts, fewer bytes) became a head
#  no reader could serve: 4,551 sessions in one night. With the vault on, every row's
#  bytes are stored and the order is plain recency, as before.
#
#  A ROW WITH NO DATE OF ITS OWN COMES AFTER EVERY DATED ONE (#11540's first server
#  check, 25 Dec 2026). Its capture time is the warehouse's clock, not the payload's
#  (R12), so a workflow journal carrying a session's id outranked the session itself
#  whenever it was captured later: 12 real sessions left the nightly build that way.
def head_rank_cte(config: Config, *, one_session: bool = False) -> str:
    """The `ranked` CTE every head query starts from; rn = 1 is the head (R9).

    `one_session` adds an indexed `session_uuid = ?` filter INSIDE the ranking,
    for a caller asking about one session many times; its parameter comes first.

    WITH NO VAULT, the head is the version whose bytes the archive holds. The archive
    keeps the larger copy, except when a smaller one holds every line of it and more
    (`owner_lines.grew_after_trimming`). Size cannot say which happened, so capture
    leaves a `took-place` event for that case and the newest such event comes first.

    The events are read ONCE, in a join, never per row: a read-only command cannot make
    the index a writer adds, and without it one lookup per session row took minutes on a
    real catalog (46,432 rows, 297,532 events; 26 Dec 2026).
    """
    stored_only = not config.keep_objects and config.archive_root is not None
    return f"""
WITH versions AS (
    SELECT s.hash, s.short, p.label, s.first_ts, s.slug, s.session_uuid, s.hidden,
           s.captured_at, s.last_ts, s.rowid AS row_id,
           COALESCE(s.session_uuid, 'row-' || s.rowid) AS chain,
           ROW_NUMBER() OVER (
               PARTITION BY COALESCE(s.session_uuid, 'row-' || s.rowid), p.label,
                            substr(s.first_ts, 1, 19)
               ORDER BY COALESCE(t.newest, 0) DESC,
                        COALESCE(s.size_bytes, -1) DESC, s.captured_at, s.rowid
           ) > 1 AS displaced
    FROM session s
    JOIN project p ON p.id = s.project_id
    LEFT JOIN (SELECT session_hash, MAX(id) AS newest FROM capture_event
               WHERE action = 'took-place' GROUP BY session_hash) t
           ON t.session_hash = s.hash
    {"WHERE s.session_uuid = ?" if one_session else ""}
),
ranked AS (
    SELECT *,
           ROW_NUMBER() OVER (
               PARTITION BY chain
               ORDER BY {"displaced, " if stored_only else ""}last_ts IS NULL,
                        COALESCE(last_ts, captured_at) DESC,
                        captured_at DESC, row_id DESC
           ) AS rn
    FROM versions
)
"""


def note_took_place(
    conn: sqlite3.Connection, config: Config, sha256: str, jsonl: Path, size: int, at: str
) -> None:
    """Record that the archive holds this just-captured version although the ranking
    says another one's bytes are there. Reads the archive only for a version the
    ranking calls displaced and no larger file replaced, so an ordinary capture costs nothing."""
    row = conn.execute(
        head_rank_cte(config, one_session=True) + "SELECT displaced FROM ranked WHERE hash = ?",
        (_session_uuid_of(conn, sha256), sha256),
    ).fetchone()
    if row is None or not row[0]:
        return
    # R1 as amended: size only orders two payloads. An archived file larger than this
    # version is not this version, and that settles most trimmed copies unread.
    if jsonl.stat().st_size > size:
        return
    if store.sha256_file(jsonl) == sha256:
        catalog.record_event(conn, sha256, "took-place", 0, "", at)


def _session_uuid_of(conn: sqlite3.Connection, sha256: str) -> str | None:
    row = conn.execute("SELECT session_uuid FROM session WHERE hash = ?", (sha256,)).fetchone()
    return None if row is None else cast("str | None", row[0])


def _heads(
    conn: sqlite3.Connection, include_hidden: bool, config: Config
) -> list[_Head]:
    """The head session of every version chain, from the catalog alone (R6).

    A head is the row with the most recent stored payload in its session_uuid's chain
    (see `head_rank_cte`) - exactly one browsable version per session (DESIGN section 6).
    Hidden rows (warmup / no-summary) are excluded unless include_hidden.
    """
    sql = (
        head_rank_cte(config)
        + "SELECT hash, short, label, first_ts, slug, session_uuid FROM ranked WHERE rn = 1"
    )
    if not include_hidden:
        sql += " AND hidden = 0"
    heads: list[_Head] = []
    for row in cast(list[tuple[object, ...]], conn.execute(sql).fetchall()):
        hash_ = cast(str, row[0])
        short = cast(str, row[1])
        label = cast(str, row[2])
        first_ts = cast("str | None", row[3])
        slug = cast("str | None", row[4])
        session_uuid = cast("str | None", row[5])
        heads.append(
            _Head(
                hash=hash_, short=short, label=label, first_ts=first_ts,
                slug=slug, session_uuid=session_uuid,
            )
        )
    return heads


def heads_for_window(
    conn: sqlite3.Connection, keep: Callable[[str | None], bool], config: Config
) -> list[_Head]:
    """Every current, visible head whose R12 first timestamp satisfies `keep`.

    Shares _heads' join and head predicate (R9), so a windowed `ccw share`
    selects among exactly the sessions a build would project - never a second
    notion of what a session is.
    """
    return [head for head in _heads(conn, False, config) if keep(head.first_ts)]


def head_for_short(conn: sqlite3.Connection, short: str, config: Config) -> _Head | None:
    """The _Head named by `short` when it is a current, visible head, else None.

    Shares head_rank_cte's ranking (one owner, R9): a row whose payload is not the
    most recent stored one in its session_uuid's chain, or a hidden row, is not a head. `ccw
    render --session` projects only a current head through this, so a superseded or
    hidden short lays down no dir the next build would immediately prune (R9/F8). A
    `short` with no row at all also returns None; the CLI distinguishes the two.
    """
    sql = (
        head_rank_cte(config)
        + "SELECT hash, short, label, first_ts, slug, session_uuid FROM ranked"
        " WHERE short = ? AND hidden = 0 AND rn = 1"
    )
    row = cast("tuple[object, ...] | None", conn.execute(sql, (short,)).fetchone())
    if row is None:
        return None
    return _Head(
        hash=cast(str, row[0]),
        short=cast(str, row[1]),
        label=cast(str, row[2]),
        first_ts=cast("str | None", row[3]),
        slug=cast("str | None", row[4]),
        session_uuid=cast("str | None", row[5]),
    )


def _read(config: Config, head: _Head) -> bytes:
    """This session's payload, through the ONE reader (R9, slice 19l).

    Lazy import: archive.py imports build.py, so the archive layer sits above
    this one and a module-level import would be a cycle.
    """
    from cc_warehouse import archive

    return archive.read_payload(
        config,
        label=head.label,
        first_ts=head.first_ts,
        session_uuid=head.session_uuid,
        short=head.short,
        sha256=head.hash,
    )
def _mirror(
    config: Config,
    label: str,
    stem: str,
    data: bytes,
    options: render.RenderOptions,
    *,
    rebuild: bool = False,
) -> str | None:
    """Refresh this session's archive folder, when an archive is configured.
    Returns the reason when the folder is HELD instead (an unreadable manifest,
    W-20260929-A82): skipped, handed to `ccw repair`'s ledger, and not an error,
    so neither this build nor the sweep that ran it fails for that alone.

    Imported lazily because archive.py imports build.py: the archive layer sits
    ABOVE this one and a module-level import would be a cycle.

    NO LONGER SWALLOWS ITS OWN FAILURES (corrected 2026-09-01, ticket 34). It
    used to catch and drop any exception here on the theory that the item is
    already stored and already reported, so a mirror failure must not be
    fatal. That theory over-reached: this function's only caller, `build()`'s
    per-head loop, already wraps it in its own `except Exception` that records
    an "error" `ItemOutcome` (the R10 "name it and carry on" pattern) and, on
    the strength of that record, correctly skips pruning for an incomplete
    build (see `build()`, "a build with any failed head keeps the last-good
    projections"). Swallowing here hid the failure from that machinery too,
    which is exactly the forbidden shape FINDINGS F7 names and DESIGN section
    13 requires ("item-level errors: report + skip item, never reclassify").
    Confirmed live 2026-08-04: a sweep-triggered build stored 642 sessions
    with zero rendered pages, invisible until a manual `ccw archive --verify`
    (cli.py's `_run_sweep` comment records it) -- silence like that is what
    this swallow produced whenever it fired.

    `rebuild` is forwarded, not dropped (ticket 31 fix): without it,
    `ccw build --rebuild` silently did nothing to an already-current archive
    folder, because `write_session_folder` defaults `rebuild=False` and runs
    its own ticket-30 guard regardless of what `ccw build` was asked to do.
    That went unnoticed because real drift (a deleted file, a renderer
    upgrade, a config change) always trips the guard anyway - `--rebuild` on
    a genuinely current folder was the only case where it mattered, and
    nothing tested that case until ticket 31 needed `--rebuild` to mean the
    same thing in both trees.
    """
    if config.archive_root is None:
        return None
    from cc_warehouse import archive

    try:
        archive.write_session_folder(
            config.archive_root,
            label,
            data,
            options,
            config.archive_timezone,
            warehouse_root=config.root,
            fallback_stem=stem,
            rebuild=rebuild,
        )
    except archive.ManifestUnreadable as exc:
        archive.record_hold(config.root, exc.directory, str(exc))
        return str(exc)
    return None


def _prune(projections: Path, expected: set[Path]) -> None:
    """Remove every projection dir not in the expected set, then any label dir it
    emptied (sanctioned in-projections deletion, R4).

    This one mechanism retires a superseded version's old-hash dir and a renamed
    project's old-label dir, and clears the emptied old label folder. It walks
    only projections/*/* and touches nothing outside projections/.

    Best-effort per dir (R5/R10): a session or label dir that vanished under us
    or cannot be removed (a concurrent writer, a permission error) is skipped so
    a filesystem error on one dir never crashes the whole build.
    """
    if not projections.is_dir():
        return
    for label_dir in sorted(projections.iterdir()):
        if not label_dir.is_dir():
            continue
        for session_dir in sorted(label_dir.iterdir()):
            if session_dir.is_dir() and session_dir not in expected:
                try:
                    shutil.rmtree(session_dir)
                except OSError:
                    continue
    for label_dir in sorted(projections.iterdir()):
        if not label_dir.is_dir():
            continue
        try:
            if not any(label_dir.iterdir()):
                label_dir.rmdir()
        except OSError:
            continue


# DESIGN section 13 / R14: build is a two-writer surface (a second concurrent
# build; the hook's detached render child), so it runs under a locks/build
# O_EXCL lock. A dead-PID lock is taken over by acquire_lock; a live holder makes
# build refuse.
_BUILD_LOCK = "build"

# A live lock holder is reported as one named item (its lock path token) so the
# CLI end report and exit code can name the refusal (R10), mirroring sweep.
_LOCK_HELD_ITEM = "locks/build"

# The lock-held outcome carries this DISTINCT action (not "error") so the CLI can
# refuse with a distinct line and a non-zero exit WITHOUT counting a no-op that
# built nothing as a built item. Public: the CLI end report keys on it.
BUILD_LOCK_HELD = "lock-held"

# A head whose every live tree already reflects it, skipped before its payload
# was ever read (ticket 31). Distinct from "built" so an all-unchanged run
# does not silently read as "0 built" with no explanation (R10/F6) - the CLI
# end report keys on it, same shape as BUILD_LOCK_HELD above.
UNCHANGED = "unchanged"

# A head that was the head when this run took its snapshot, but that a newer row
# of the same session_uuid has since superseded (open item W-20260929-A58,
# ruling option A, 2026-09-29). A NON-failure: nothing is wrong, the hook simply
# captured a newer version while the build was running, and that newer version is
# the hook render child's to render now and the next build's to confirm. Public:
# the CLI end report keys on it, same shape as UNCHANGED above.
SUPERSEDED = "superseded"

# A head whose archive folder has an unreadable manifest (W-20260929-A82; ruling:
# Gavin, "treat the folder as held"). A NON-failure for this run: the folder is
# skipped, handed to `ccw repair`'s refusal ledger (`archive.record_hold`), and
# counted and alerted there, so the build and the sweep that ran it stay green.
HELD = "held"


def current_hash(conn: sqlite3.Connection, session_uuid: str, config: Config) -> str | None:
    """The hash of this session's head now, or None when it has no row. One indexed
    lookup (idx_session_uuid), cheap enough to ask per head on a full build."""
    row = cast(
        "tuple[str] | None",
        conn.execute(
            head_rank_cte(config, one_session=True) + "SELECT hash FROM ranked WHERE rn = 1",
            (session_uuid,),
        ).fetchone(),
    )
    return row[0] if row is not None else None


def why_not_head(conn: sqlite3.Connection, short: str, config: Config) -> str:
    """Why a stored version has no pages of its own, for `ccw render --session`."""
    hidden, uuid = cast(
        "tuple[int, str | None]",
        conn.execute(
            "SELECT hidden, session_uuid FROM session WHERE short = ?", (short,)
        ).fetchone(),
    )
    current = current_hash(conn, uuid, config) if uuid is not None else None
    row = conn.execute("SELECT short FROM session WHERE hash = ?", (current,)).fetchone()
    if row is not None and row[0] != short:
        return f"is not its session's current version, s:{row[0]} is"
    return "is hidden (no summary and little work in it)" if hidden else "is not current"


def _superseded_by(conn: sqlite3.Connection, head: _Head, config: Config) -> str | None:
    """The hash that has replaced `head` as its session's head since the snapshot,
    or None when `head` is still current.

    Asks `current_hash`, the same ranking the snapshot used (`head_rank_cte`, R9), so a
    head the snapshot chose is still chosen here unless a row has arrived since. NOT
    `catalog.latest_version`: that names the newest row, stored or not, and would call
    every head this rule keeps superseded by the copy the archive refused (#11437).
    A row with no session_uuid is its own singleton chain and can never be
    superseded, so it is never asked about.
    """
    if head.session_uuid is None:
        return None
    latest = current_hash(conn, head.session_uuid, config)
    if latest is None or latest == head.hash:
        return None
    return latest


def _archive_dir_for(config: Config, head: _Head) -> Path | None:
    """This head's archive folder, computed from catalog columns alone - no
    store or archive read (ticket 31). `None` when no archive is configured.

    SAFE BY CONSTRUCTION, same argument ticket 30 already relies on in
    `archive._migrate_locked`: this is the SAME `archive_dir` call
    `_mirror`/`archive.read_payload` make from the same `_Head` columns (R9 -
    one naming function). If `first_ts` or `session_uuid` is ever missing or
    disagrees with the payload's own parse, the computed path simply is not
    the real folder - no manifest is found there, `folder_is_current` returns
    False, and the caller falls through to the full read-parse-render path.
    That can only ever cause an UNNECESSARY rebuild, never a wrongful skip.
    """
    if config.archive_root is None:
        return None
    return archive_dir(
        config.archive_root,
        head.label,
        head.first_ts,
        head.session_uuid,
        config.archive_timezone,
        fallback_stem=session_stem(head.session_uuid, head.short),
    )


def _head_is_current(
    config: Config, head: _Head, projection: Path, options: render.RenderOptions
) -> bool:
    """True only when EVERY tree this deployment actually keeps already
    reflects this exact head - so `build()` can skip reading its payload at
    all (ticket 31, mirroring ticket 30's `archive.folder_is_current` for
    `ccw archive`).

    Independently correct rather than leaning on `config.py` refusing
    `keep_projections=False` with no `archive_root`: if NEITHER tree is in
    use, nothing was ever proven current, so this returns False rather than
    trivially True for every head.

    Imports `archive` lazily, same reason `_read`/`_mirror` do (archive.py
    imports build.py; a module-level import here would be a cycle).
    """
    from cc_warehouse import archive

    checked = False
    if config.keep_projections:
        if not archive.pages_are_current(projection, head.hash, options):
            return False
        checked = True
    folder = _archive_dir_for(config, head)
    if folder is not None:
        deep = True
        recheck = _RECHECK_ONLY.value
        if recheck is not None and config.archive_root is not None:
            try:
                relative = folder.relative_to(config.archive_root).as_posix()
            except ValueError:
                relative = None
            deep = relative is None or relative in recheck
        current = (
            archive.folder_is_current(folder, head.hash, options)
            if deep
            else archive.folder_is_current(folder, head.hash, options, deep=False)
        )
        if not current:
            return False
        # folder_is_current checks the five GENERATED_NAMES files but never
        # the JSONL beside them; ccw build (no flags) has always happened to
        # restore a deleted archive JSONL as a side effect of always reading
        # from the store first. Keep that repair alive explicitly rather than
        # losing it silently as a side effect of skipping the read (operator
        # decision, 2026-08-20) - one glob() per head, not a new read.
        if archive.sole_jsonl(folder) is None:
            return False
        checked = True
    return checked


@dataclass
class _Recheck:
    """The folders this build re-hashes (cc-warehouse #8701); None is all of
    them. Module state rather than a parameter threaded through every layer,
    because the per-head check runs in `parallel`'s worker threads, which a
    ContextVar would not reach (it would read the default, which is the safe
    full check, and silently undo the fix). Set only under the build lock, and
    always reset, so one build cannot leak it into the next."""

    value: frozenset[str] | None = None


_RECHECK_ONLY = _Recheck()


def build(
    config: Config,
    *,
    rebuild: bool = False,
    include_hidden: bool = False,
    root_guard: "archive.RootGuard | None" = None,
    recheck_only: frozenset[str] | None = None,
) -> BatchReport:
    """Project the catalog head sessions; --rebuild regenerates every file.

    Runs under a locks/build O_EXCL lock (R14/DESIGN section 13): a live holder
    makes build a no-op that projects nothing and returns a single lock-held
    outcome for the CLI to refuse on; a dead-PID lock is taken over.

    INCREMENTAL, TWO LAYERS DEEP (ticket 31). A head whose every live tree
    already reflects it (`_head_is_current`) is skipped before its payload is
    ever read from the store - not merely left mtime-stable after a render
    that happened anyway, which is what this promised before ticket 31 and is
    now the WEAKER, write-time-only half of the guarantee for a head that
    still needs a real render. --rebuild bypasses the skip and writes
    unconditionally, in both trees (`_mirror` forwards it, ticket 31 fix - it
    used to be silently dropped). `_prune` still sees every head regardless of
    whether it was skipped: `expected` is populated before the skip check, so
    a skipped-but-current session's projection dir is never mistaken for
    retired. Retired dirs (superseded versions, relocated labels) are pruned
    ONLY after a fully-successful build; a build with any failed head keeps
    the last-good projections instead so a render failure never strands a
    session with zero projections (F7/F9), and a later clean build
    reconciles. Item failures are reported and the batch continues (R10);
    nothing outside projections/ moves.

    `root_guard` (W-20261002-A72) is passed by the sweep-triggered build only:
    each head that is about to be WRITTEN is checked against the archive root
    first, and a vanished root pauses the build instead of failing every head
    after it. A root that never comes back stops the build with one outcome
    and, like any incomplete build, prunes nothing. `ccw build` itself passes
    none and behaves exactly as before.

    `recheck_only` (cc-warehouse #8701) is passed by the sweep-triggered build
    only, from `archive.dirty_folders`: a folder outside the set gets
    `folder_is_current(deep=False)`, which skips the sub-agent and companion
    re-hash and nothing else. None, the default, is the full check everywhere.
    """
    root = config.root
    projections = root / "projections"
    options = render_options(config)
    # Ticket 44a: `_mirror` writes into the archive, so an unproven root refuses
    # the build at entry, projections included, rather than failing every head.
    from cc_warehouse import archive

    refused = archive.root_refusal(config)
    if refused is not None:
        return refused
    if not store.acquire_lock(root, _BUILD_LOCK):
        return BatchReport(
            (ItemOutcome(_LOCK_HELD_ITEM, BUILD_LOCK_HELD, "build lock held by a live holder"),)
        )
    _RECHECK_ONLY.value = recheck_only
    try:
        conn = catalog.open_catalog(root)
        try:
            return _build_heads(
                config,
                conn,
                projections,
                options,
                rebuild=rebuild,
                include_hidden=include_hidden,
                guard=root_guard,
            )
        finally:
            conn.close()
    finally:
        _RECHECK_ONLY.value = None
        store.release_lock(root, _BUILD_LOCK)


def _build_heads(
    config: Config,
    conn: sqlite3.Connection,
    projections: Path,
    options: render.RenderOptions,
    *,
    rebuild: bool,
    include_hidden: bool,
    guard: "archive.RootGuard | None" = None,
) -> BatchReport:
    """The body of `build()`, run under its lock with one catalog connection.

    THE SNAPSHOT GOES STALE, and on the network share it goes stale for hours
    (open item W-20260929-A58). The heads are read once, then acted on one by
    one; the SessionEnd hook does not take locks/build, so it can insert a newer
    version of a session the loop has not reached yet and rewrite that session's
    archive JSONL. Measured live 2026-09-28 (5f32 -> 086a): acting on the stale
    head then failed the read with the vault retired, would have written a
    misleading `replace_refused` into the manifest with the vault kept, and would
    have pruned the new head's projection dir with projections kept. So:

    - Each head is re-checked against the catalog just before anything is done
      with it, and a superseded one is reported as SUPERSEDED and left alone. The
      check sits ahead of `_head_is_current` as well as ahead of the read,
      because an UNCHANGED stale head is the same prune hazard as a built one.
    - The prune's `expected` set also takes every head that is current at prune
      time, so a version that lands after its old head was already handled (or
      in the sub-second gap between a re-check and the read) is kept out of the
      prune.
      The old head's dir stays this run; the next build retires it.

    `archive.read_payload`'s refusal to serve a hash the archive does not hold
    stays exactly as it was, as the backstop for that sub-second gap (R5/F7).

    THE CURRENCY CHECKS RUN IN A BOUNDED POOL, one chunk at a time (ticket 46,
    W-20260929-A91). On the network share each check is several files at 50 ms
    apiece, and 30k of them took over two hours one at a time. A chunk of
    `parallel.READ_CHUNK` heads is checked concurrently, then acted on in order,
    here, on this thread, exactly as before: the supersede re-check still comes
    first, a check that raised is re-raised by `.get()` inside the same `try` and
    becomes that head's "error" (R10), and every write stays serial. A check is
    therefore at most one chunk old when it is acted on, never hours
    (tests/test_parallel_reads.py::test_the_build_checks_at_most_one_chunk_ahead_of_acting).
    Heads are distinct sessions with distinct folders, so acting on one cannot
    change another's answer.
    """
    from cc_warehouse import archive

    heads = _heads(conn, include_hidden, config)
    outcomes: list[ItemOutcome] = []
    expected: set[Path] = set()
    done = 0
    for chunk in parallel.chunks(heads):
        directories = [
            projection_dir(projections, head.label, head.first_ts, head.slug, head.short)
            for head in chunk
        ]
        checks: list[parallel.Read[bool]] = (
            [parallel.Read(False)] * len(chunk)
            if rebuild
            else parallel.map_reads(
                lambda pair: _head_is_current(config, pair[0], pair[1], options),
                list(zip(chunk, directories, strict=True)),
            )
        )
        paused_before = len(guard.pauses) if guard is not None else 0
        for head, directory, check in zip(chunk, directories, checks, strict=True):
            # A head the pool found current writes nothing, so it never pays for
            # a root check (W-20261002-A72); only a head about to be written does.
            if guard is None or not (rebuild or check.error is not None or not check.value):
                _build_head(
                    config, conn, head, directory, check, options, outcomes, expected, rebuild
                )
                done += 1
                continue
            attempt = _GuardedHead(
                config, conn, head, directory, check, options, expected, rebuild,
                guard=guard,
                paused_before=paused_before,
            )
            try:
                outcomes.extend(guard.run(head.short, attempt, _any_error))
            except archive.RootLost:
                outcomes.append(guard.lost_outcome(len(heads) - done))
                outcomes.extend(guard.pauses)
                return BatchReport(tuple(outcomes))
            done += 1
    try:
        outcomes.extend(_settle_older_folders(config, conn, heads, options, guard))
    except archive.RootLost:
        assert guard is not None
        outcomes.append(guard.lost_outcome(0))
        outcomes.extend(guard.pauses)
        return BatchReport(tuple(outcomes))
    # Prune retired dirs ONLY on a fully-successful build. If any head errored
    # the new tree is incomplete, so keeping the last-good projections is the
    # conservative branch (F7/F9); the next clean build reconciles.
    if config.keep_projections and not any(
        outcome.action == "error" for outcome in outcomes
    ):
        # Every head current NOW is kept too, not only the snapshot's (see the
        # docstring). When that read fails, nothing is pruned: a missed prune is
        # the next build's to do, a wrongful one deletes a current page.
        try:
            current = _heads(conn, include_hidden, config)
        except sqlite3.Error:
            return BatchReport(tuple(outcomes))
        for head in current:
            expected.add(
                projection_dir(projections, head.label, head.first_ts, head.slug, head.short)
            )
        _prune(projections, expected)
    if guard is not None:
        outcomes.extend(guard.pauses)
    return BatchReport(tuple(outcomes))


def _settle_older_folders(
    config: Config,
    conn: sqlite3.Connection,
    heads: list[_Head],
    options: render.RenderOptions,
    guard: "archive.RootGuard | None",
) -> list[ItemOutcome]:
    """Refresh a session's folders under the projects it has moved on from (#13256).

    A session that changes project directory has one archive folder per project,
    and side files keep reaching all of them. Only the head's folder was ever
    checked here, so an older one's manifest went stale and `ccw archive
    --verify` named it damaged.

    Each folder is rendered from its OWN transcript, never the head's. One that is
    not on disk is left absent. Only a folder that changed or failed is reported.
    """
    from cc_warehouse import archive

    if config.archive_root is None:
        return []
    current = {_archive_dir_for(config, head) for head in heads}
    rows = cast(
        "list[tuple[str, str, str, str | None, str | None, str]]",
        conn.execute(
            head_rank_cte(config)
            + "SELECT hash, short, label, first_ts, slug, session_uuid FROM ranked"
            " WHERE displaced = 0 AND rn > 1 AND hidden = 0"
        ).fetchall(),
    )
    outcomes: list[ItemOutcome] = []
    for row in rows:
        older = _Head(*row)
        folder = _archive_dir_for(config, older)
        if folder is None or folder in current:
            continue

        def settle(older: _Head = older, folder: Path = folder) -> list[ItemOutcome]:
            try:
                jsonl = archive.sole_jsonl(folder)
                if jsonl is None:
                    return []
                data = jsonl.read_bytes()
                if archive.folder_is_current(folder, store.sha256_hex(data), options):
                    return []
                stem = session_stem(older.session_uuid, older.short)
                held = _mirror(config, older.label, stem, data, options)
            except Exception as exc:  # noqa: BLE001 - R10: name it and carry on
                return [ItemOutcome(older.short, "error", describe_failure(exc))]
            return [ItemOutcome(older.short, "built" if held is None else HELD, held or "")]

        outcomes.extend(settle() if guard is None else guard.run(older.short, settle, _any_error))
    return outcomes


def _any_error(outcomes: list[ItemOutcome]) -> bool:
    return any(outcome.action == "error" for outcome in outcomes)


class _GuardedHead:
    """One head's `_build_head`, as a retryable attempt for the root guard.

    The pool's currency answer was taken before the head was acted on. When
    that check raised, when the root went away after it (a pause since the
    chunk was checked), or when this is the retry after a failure, it is taken
    again here, on this thread, so a check that failed because the share was
    away is not acted on after the share is back.
    """

    def __init__(
        self,
        config: Config,
        conn: sqlite3.Connection,
        head: _Head,
        directory: Path,
        check: "parallel.Read[bool]",
        options: render.RenderOptions,
        expected: set[Path],
        rebuild: bool,
        *,
        guard: "archive.RootGuard",
        paused_before: int,
    ) -> None:
        self.args = (config, conn, head, directory, options, expected, rebuild)
        self.check = check
        self.guard = guard
        self.paused_before = paused_before
        self.calls = 0

    def __call__(self) -> list[ItemOutcome]:
        config, conn, head, directory, options, expected, rebuild = self.args
        check = self.check
        stale = len(self.guard.pauses) > self.paused_before or check.error is not None
        if not rebuild and (self.calls > 0 or stale):
            try:
                check = parallel.Read(_head_is_current(config, head, directory, options))
            except Exception as exc:  # noqa: BLE001 - re-raised by .get(), as the pool does
                check = parallel.Read[bool](error=exc)
        self.calls += 1
        outcomes: list[ItemOutcome] = []
        _build_head(config, conn, head, directory, check, options, outcomes, expected, rebuild)
        return outcomes


def _build_head(
    config: Config,
    conn: sqlite3.Connection,
    head: _Head,
    directory: Path,
    current: "parallel.Read[bool]",
    options: render.RenderOptions,
    outcomes: list[ItemOutcome],
    expected: set[Path],
    rebuild: bool,
) -> None:
    """Act on one head, on the calling thread: the loop body `_build_heads` has
    always had, with `_head_is_current`'s answer handed in from the pool."""
    expected.add(directory)
    try:
        newer = _superseded_by(conn, head, config)
        if newer is not None:
            outcomes.append(
                ItemOutcome(
                    head.short, SUPERSEDED,
                    f"superseded during this run by {newer[:12]}",
                )
            )
            return
        if not rebuild and current.get():
            outcomes.append(ItemOutcome(head.short, UNCHANGED, ""))
            return
        data = _read(config, head)
        if config.keep_projections:
            write_projection(directory, data, options, force=rebuild)
        # `ccw build` has to keep meaning something once the old tree is
        # retired: it is the verb that rebuilds after a render change,
        # so it rebuilds whichever tree still exists (slice 19j).
        held = _mirror(
            config,
            head.label,
            session_stem(head.session_uuid, head.short),
            data,
            options,
            rebuild=rebuild,
        )
        if held is not None:
            # W-20260929-A82: an unreadable manifest holds the folder for repair.
            outcomes.append(ItemOutcome(head.short, HELD, held))
            return
        outcomes.append(ItemOutcome(head.short, "built", ""))
    except Exception as exc:  # report and continue past a bad item (R10)
        from cc_warehouse import archive

        if isinstance(exc, archive.ArchivedCopyDiffers):
            # `ccw repair` checks a held folder on every run, in or out of its
            # sample, and can put the transcript back from ~/.claude (#13012).
            archive.record_hold(config.root, exc.directory, str(exc))
        outcomes.append(ItemOutcome(head.short, "error", describe_failure(exc)))
