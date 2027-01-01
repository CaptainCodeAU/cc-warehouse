"""`ccw search`: one read-only full-text search over several machines' archive
roots (#8549; BRAINSTORM v1.1 "FTS5 search projection"; DESIGN 15 2026-12-10).

The index is `<warehouse>/search.sqlite`, a DISPOSABLE projection: every row
comes from an archive root and `--update --rebuild` makes it again from
nothing. Archive roots are only ever READ (R1, F9): nothing in this module
opens a file under a root for writing, and the tests prove it by snapshot.

What is indexed, per session folder: the user prompts and the assistant's text
blocks of the session JSONL (never tool calls or tool output, which are most of
the bytes), plus the session's title as one row of its own. The JSONL is read,
not transcript.md, because a hidden session has no transcript.md and a
machine with keep_projections=false has none at all.

Incremental: a folder whose JSONL has the same size and mtime as last time is
not opened. A folder gone from its root loses its rows. A root that cannot be
read keeps its rows and is named, at the update and under every search.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import socket
import sqlite3
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from cc_warehouse import archive, build, parallel, parser, share, store
from cc_warehouse.config import Config, SearchRoot

INDEX_NAME = "search.sqlite"
# The lock `ccw search --update` holds while it writes the index, and the one
# `ccw sweep` holds while it reads ~/.claude and writes the archive. The second
# is only ever TESTED here (the starter's tweak (c)): the local root is never
# read by a second heavy reader while a sweep runs.
UPDATE_LOCK = "search"
SWEEP_LOCK = "sweep"
# Every batch that writes this machine's archive, as `doctor._BATCH_LOCK_NAMES`
# lists them (a test pins the two equal). The local root is skipped while any
# is held: measured 10 Dec 2026, the sweep job releases "sweep" and then runs
# its archive build under "build" for most of an hour, and an update that
# watched "sweep" alone read the archive during that build.
BATCH_LOCKS = ("sweep", "build", "import", "migrate", "relocate", "archive", "ended")
# Absolute paths: a scheduled job or a narrow PATH may not hold /usr/sbin
# (measured 10 Dec 2026: every unmount failed with "No such file: diskutil").
DISKUTIL = "/usr/sbin/diskutil"
OSASCRIPT = "/usr/bin/osascript"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS root (
    machine TEXT PRIMARY KEY,
    path TEXT NOT NULL,
    last_try TEXT,
    last_ok TEXT,
    status TEXT
);
CREATE TABLE IF NOT EXISTS session (
    id INTEGER PRIMARY KEY,
    machine TEXT NOT NULL,
    folder TEXT NOT NULL,
    label TEXT NOT NULL,
    uuid TEXT,
    day TEXT,
    first_ts TEXT,
    key TEXT NOT NULL,
    title TEXT,
    hidden INTEGER NOT NULL DEFAULT 0,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    UNIQUE (machine, folder)
);
CREATE TABLE IF NOT EXISTS message (
    id INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES session(id)
);
CREATE INDEX IF NOT EXISTS idx_message_session ON message(session_id);
"""
_MSG_TABLE = """
CREATE VIRTUAL TABLE IF NOT EXISTS msg USING fts5(
    text, role UNINDEXED, ts UNINDEXED,
    tokenize = 'unicode61 remove_diacritics 2'
);
"""

_FOLDER_DAY_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})-")
_SNIPPET = "snippet(msg, 0, '[', ']', '...', 14)"


class SearchError(Exception):
    """A search the operator asked for that cannot be run as asked (exit 2)."""


class NoIndex(SearchError):
    """Nothing has been indexed on this machine yet."""


class Busy(SearchError):
    """An update is writing the index."""


# ---------------------------------------------------------------------------
# Roots
# ---------------------------------------------------------------------------


def roots_of(config: Config) -> tuple[SearchRoot, ...]:
    """The configured roots, or this machine's own archive_root named by host."""
    if config.search_roots:
        return config.search_roots
    if config.archive_root is not None:
        return (SearchRoot(machine=_host(), path=config.archive_root),)
    return ()


def _host() -> str:
    return socket.gethostname().split(".")[0] or "this-machine"


def _is_local(config: Config, root: SearchRoot) -> bool:
    if config.archive_root is None:
        return False
    try:
        return root.path.resolve() == config.archive_root.resolve()
    except OSError:
        return False


def _reachable(path: Path) -> bool:
    try:
        return (path / archive.ROOT_MARKER).is_file()
    except OSError:
        return False


VOLUMES = Path("/Volumes")


def _mount_points() -> set[Path]:
    try:
        return {p for p in VOLUMES.iterdir() if os.path.ismount(p)}
    except OSError:
        return set()


def mount_share(url: str, path: Path) -> list[Path]:
    """Mount a share URL with macOS's own `mount volume`, so the login comes
    from the Keychain and never passes through this process.

    Returns every mount point that appeared under /Volumes during the call,
    which is exactly what this run may unmount afterwards: a share that was
    already mounted never appears in the list, and a share macOS mounted under
    another name (`<name>-1`, beside a stale folder) still does, so it is not
    left behind. `path` is where the root is expected; reaching it is checked
    by the caller."""
    del path
    before = _mount_points()
    try:
        subprocess.run(
            [OSASCRIPT, "-e", f"mount volume {json.dumps(url)}"],
            capture_output=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass
    return sorted(_mount_points() - before)


# How many times, and how many seconds apart, an unmount is tried. Measured
# 10 Dec 2026: after a long read of a share, `diskutil unmount` failed for 2 of
# 3 shares and one that reported success was still mounted afterwards, while
# the same unmounts succeeded every time a few minutes later and in a short
# replay. Something briefly holds a share a long read has just used, so the
# unmount waits and tries again, and success is judged by the mount point
# being gone, never by the exit code alone.
UNMOUNT_TRIES = 6
UNMOUNT_WAIT_SECONDS = 5.0


def unmount_share(path: Path) -> str | None:
    """Unmount one mount point this run mounted. None once it is gone;
    otherwise diskutil's own words from the last try."""
    reason = "not tried"
    for attempt in range(UNMOUNT_TRIES):
        if attempt:
            time.sleep(UNMOUNT_WAIT_SECONDS)
        try:
            done = subprocess.run(
                [DISKUTIL, "unmount", str(path)],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            reason = " ".join((done.stdout + " " + done.stderr).split()) or (
                f"diskutil exit {done.returncode}"
            )
        except (OSError, subprocess.SubprocessError) as exc:
            reason = f"{type(exc).__name__}: {exc}"
        if not os.path.ismount(path):
            return None
        reason = f"still mounted after diskutil said: {reason}"
    return reason


def _heartbeat(path: Path) -> str | None:
    """The `at` of the root's `_heartbeat.json`, or None."""
    try:
        data = json.loads((path / "_heartbeat.json").read_bytes())
    except (OSError, ValueError):
        return None
    if isinstance(data, dict):
        at = cast(dict[str, object], data).get("at")
        return at if isinstance(at, str) else None
    return None


# ---------------------------------------------------------------------------
# The index file
# ---------------------------------------------------------------------------


def index_path(config: Config) -> Path:
    return config.root / INDEX_NAME


def _connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.executescript(_SCHEMA + _MSG_TABLE)
    return conn


# ---------------------------------------------------------------------------
# Reading one session folder
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Session:
    uuid: str | None
    key: str
    title: str | None
    hidden: bool
    first_ts: str | None
    messages: tuple[tuple[str, str, str], ...]  # (role, ts, text)


def session_jsonl(folder: Path) -> Path | None:
    """The session's own JSONL in an archive folder: `<uuid>.jsonl` when the
    folder name carries the uuid, else the one JSONL that is not a known
    companion (prompts.jsonl)."""
    _, _, tail = folder.name.partition("_")
    if tail:
        named = folder / f"{tail}.jsonl"
        if named.is_file():
            return named
    candidates = sorted(
        p for p in folder.glob("*.jsonl") if p.is_file() and p.name != "prompts.jsonl"
    )
    return candidates[0] if candidates else None


def _messages(data: bytes) -> list[tuple[str, str, str]]:
    found: list[tuple[str, str, str]] = []
    for entry in parser.entries_of(data):
        kind = entry.get("type")
        if kind not in ("user", "assistant"):
            continue
        message = entry.get("message")
        if not isinstance(message, dict):
            continue
        content = cast(dict[str, object], message).get("content")
        text = parser.extract_text(content)
        if not text:
            continue
        stamp = entry.get("timestamp")
        found.append((str(kind), stamp if isinstance(stamp, str) else "", text))
    return found


def _read_session(data: bytes) -> _Session:
    parsed = parser.parse_session(data)
    title = parsed.custom_title or parsed.ai_title or parsed.summary or None
    return _Session(
        uuid=parsed.session_uuid,
        key=hashlib.sha256(data).hexdigest()[:12],
        title=title,
        hidden=parsed.hidden,
        first_ts=parsed.first_ts,
        messages=tuple(_messages(data)),
    )


def _folder_day(folder: Path, first_ts: str | None) -> str | None:
    match = _FOLDER_DAY_RE.match(folder.name)
    if match:
        return f"{match.group(1)}-{match.group(2)}-{match.group(3)}"
    return first_ts[:10] if first_ts else None


class _CatalogKeys:
    """The local catalog's s: keys, read-only (the starter's tweak (a)): a hit
    on this machine's own root prints the key `ccw render --session` takes."""

    def __init__(self, config: Config) -> None:
        self._config = config
        self._conn: sqlite3.Connection | None = None
        path = config.root / "catalog.sqlite"
        if path.is_file():
            try:
                self._conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            except sqlite3.Error:
                self._conn = None

    def key(self, full_hash: str, uuid: str | None) -> str | None:
        if self._conn is None:
            return None
        try:
            row = self._conn.execute(
                "SELECT short FROM session WHERE hash = ?", (full_hash,)
            ).fetchone()
            if row is None and uuid:
                row = self._conn.execute(
                    build.head_rank_cte(self._config, one_session=True)
                    + "SELECT short FROM ranked WHERE rn = 1",
                    (uuid,),
                ).fetchone()
        except sqlite3.Error:
            return None
        return str(row[0]) if row is not None else None

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()


# ---------------------------------------------------------------------------
# Update
# ---------------------------------------------------------------------------


@dataclass
class RootReport:
    machine: str
    path: Path
    status: str = "ok"  # ok | not-reachable | sweep-running
    folders: int = 0
    read: int = 0
    unchanged: int = 0
    removed: int = 0
    mounted: list[Path] = field(default_factory=lambda: list[Path]())
    unmount_failed: list[tuple[Path, str]] = field(default_factory=lambda: list[tuple[Path, str]]())
    heartbeat: str | None = None
    failed: list[tuple[str, str]] = field(default_factory=lambda: list[tuple[str, str]]())


@dataclass
class UpdateReport:
    roots: list[RootReport] = field(default_factory=lambda: list[RootReport]())
    index: Path | None = None
    # Machines whose rows were in the index but which no config names any
    # more: their rows are dropped, so a renamed root is never listed twice.
    dropped_machines: list[tuple[str, int]] = field(default_factory=lambda: list[tuple[str, int]]())

    @property
    def ok(self) -> bool:
        return all(r.status == "ok" and not r.failed and not r.unmount_failed for r in self.roots)


def update(
    config: Config,
    *,
    rebuild: bool = False,
    mount: Callable[[str, Path], list[Path]] | None = None,
    unmount: Callable[[Path], str | None] | None = None,
) -> UpdateReport:
    """Bring the index up to date with every configured root.

    A fresh index (none yet, or `rebuild`) is built in a temp file beside the
    live one and moved into place with os.replace (R2); otherwise each session
    is replaced in its own transaction, as the catalog does. The caller holds
    UPDATE_LOCK."""
    do_mount = mount or mount_share
    do_unmount = unmount or unmount_share
    target = index_path(config)
    config.root.mkdir(parents=True, exist_ok=True)
    fresh = rebuild or not target.is_file()
    # One fixed temp name: the caller holds UPDATE_LOCK, so no other run can be
    # using it, and a temp file a crashed run left is overwritten, not piled up.
    work = target.with_name(f"{INDEX_NAME}.tmp") if fresh else target
    if fresh:
        # Emptied with the store's own atomic write, never deleted (R4): a temp
        # index a crashed run left must not seed this one with stale rows.
        store.atomic_write(work, b"")
    report = UpdateReport(index=target)
    conn = _connect(work)
    if rebuild and target.is_file():
        _carry_forward(target, conn)
    keys = _CatalogKeys(config)
    try:
        configured = roots_of(config)
        report.dropped_machines = _drop_unconfigured(conn, {r.machine for r in configured})
        for root in configured:
            if root.machine == config.ask_machine:
                # The server indexes this one now. Its old rows are left as they are, and
                # no search shows them (#11540).
                continue
            rep = RootReport(machine=root.machine, path=root.path)
            report.roots.append(rep)
            _update_root(conn, config, root, rep, keys, do_mount, do_unmount)
        conn.commit()
        if fresh:
            # A rebuild starts from a copy and replaces every reachable row,
            # which leaves free pages and a fragmented FTS index (measured: a
            # 55.6 MB index came back at 66.7 MB). Compact before it goes live.
            conn.execute("INSERT INTO msg (msg) VALUES ('optimize')")
            conn.commit()
            conn.execute("VACUUM")
    finally:
        keys.close()
        conn.close()
    if fresh:
        os.replace(work, target)
    return report


def _drop_unconfigured(conn: sqlite3.Connection, machines: set[str]) -> list[tuple[str, int]]:
    dropped: list[tuple[str, int]] = []
    indexed = [
        str(r[0])
        for r in conn.execute("SELECT machine FROM root UNION SELECT machine FROM session")
    ]
    for machine in sorted(set(indexed) - machines):
        ids = [
            int(r[0]) for r in conn.execute("SELECT id FROM session WHERE machine = ?", (machine,))
        ]
        with conn:
            for sid in ids:
                _drop_session(conn, sid)
            conn.execute("DELETE FROM root WHERE machine = ?", (machine,))
        dropped.append((machine, len(ids)))
    return dropped


def locked_update(config: Config, *, rebuild: bool = False) -> UpdateReport | None:
    """`update` under UPDATE_LOCK, or None when another update holds it. The
    lock covers the index only, never an archive root, so it is not one of
    doctor's batch locks."""
    config.root.mkdir(parents=True, exist_ok=True)
    if not store.acquire_lock(config.root, UPDATE_LOCK):
        return None
    try:
        return update(config, rebuild=rebuild)
    finally:
        store.release_lock(config.root, UPDATE_LOCK)


def _carry_forward(old: Path, conn: sqlite3.Connection) -> None:
    """Start a rebuild from a copy of the old index with every session marked
    unread, so each reachable root is read again in full while a root that
    cannot be reached today keeps its rows and its last-seen time. An old index
    that cannot be copied is not carried: the rebuild then starts empty."""
    try:
        source = sqlite3.connect(f"file:{old}?mode=ro", uri=True)
        try:
            source.backup(conn)
        finally:
            source.close()
        conn.execute("UPDATE session SET size = -1, mtime_ns = -1")
        conn.commit()
    except sqlite3.Error:
        conn.executescript(
            "DELETE FROM msg; DELETE FROM message; DELETE FROM session; DELETE FROM root;"
        )
        conn.executescript(_SCHEMA + _MSG_TABLE)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _update_root(
    conn: sqlite3.Connection,
    config: Config,
    root: SearchRoot,
    rep: RootReport,
    keys: _CatalogKeys,
    do_mount: Callable[[str, Path], list[Path]],
    do_unmount: Callable[[Path], str | None],
) -> None:
    now = _now()
    conn.execute(
        "INSERT INTO root (machine, path, last_try, status) VALUES (?, ?, ?, ?)"
        " ON CONFLICT(machine) DO UPDATE SET path = excluded.path, last_try = excluded.last_try",
        (root.machine, str(root.path), now, "trying"),
    )
    local = _is_local(config, root)
    if local and any(store.lock_is_held(config.root, name) for name in BATCH_LOCKS):
        rep.status = "sweep-running"
        conn.execute("UPDATE root SET status = ? WHERE machine = ?", (rep.status, root.machine))
        conn.commit()
        return
    if not _reachable(root.path) and root.mount:
        rep.mounted = do_mount(root.mount, root.path)
    try:
        if not _reachable(root.path):
            rep.status = "not-reachable"
            conn.execute("UPDATE root SET status = ? WHERE machine = ?", (rep.status, root.machine))
            conn.commit()
            return
        rep.heartbeat = _heartbeat(root.path)
        _index_folders(conn, root, rep, keys if local else None)
        conn.execute(
            "UPDATE root SET status = 'ok', last_ok = ? WHERE machine = ?",
            (now, root.machine),
        )
        conn.commit()
    except sqlite3.Error as exc:
        # R10: an index write that fails is this root's failure, named; the
        # other roots still run.
        rep.failed.append(("(index)", f"{type(exc).__name__}: {exc}"))
    finally:
        for point in rep.mounted:
            problem = do_unmount(point)
            if problem is not None:
                rep.unmount_failed.append((point, problem))


@dataclass(frozen=True)
class _Read:
    """One folder's answer from a pool worker: unchanged, or read and parsed."""

    size: int
    mtime_ns: int
    full_hash: str | None = None
    session: _Session | None = None


def _read_folder(
    found: tuple[Path, os.stat_result], previous: tuple[int, int, int] | None
) -> _Read:
    """When the folder's JSONL (found and stat-ed by the pool's weigh step)
    changed, read and parse it. Runs on a `parallel.map_reads` worker: READS
    ONLY, and no SQLite connection. The weight is what lets the pool cap the
    bytes all workers hold at once (parallel.READ_BUDGET_BYTES)."""
    jsonl, stat = found
    # NOT identity (R1, F1): this asks only "has this file changed since the
    # index last read it", for a disposable index. Hashing instead would read
    # every payload over the share on every update. A same-size rewrite with
    # its mtime kept is missed until `--update --rebuild` (DESIGN 15,
    # 2026-12-10, item 4). Sanctioned by name in tests/test_fences.py.
    if previous is not None and previous[1] == stat.st_size and previous[2] == stat.st_mtime_ns:
        return _Read(stat.st_size, stat.st_mtime_ns)
    with jsonl.open("rb") as handle:
        data = handle.read()
    return _Read(
        stat.st_size,
        stat.st_mtime_ns,
        full_hash=hashlib.sha256(data).hexdigest(),
        session=_read_session(data),
    )


def _index_folders(
    conn: sqlite3.Connection,
    root: SearchRoot,
    rep: RootReport,
    keys: _CatalogKeys | None,
) -> None:
    known: dict[str, tuple[int, int, int]] = {
        str(folder): (int(sid), int(size), int(mtime))
        for sid, folder, size, mtime in conn.execute(
            "SELECT id, folder, size, mtime_ns FROM session WHERE machine = ?", (root.machine,)
        )
    }
    try:
        folders = list(archive.walk_folders(root.path))
    except OSError as exc:
        # The root went away mid-walk: keep every row, say so.
        rep.failed.append(("(walk)", f"{type(exc).__name__}: {exc}"))
        return
    seen: set[str] = set()
    # Filled by `weigh` on a pool worker and read by `read` for the same item,
    # so the JSONL is found and stat-ed once. `map_reads` skips `weigh` when it
    # runs inline (one item, or one worker), so `read` finds it itself then.
    located: dict[Path, tuple[Path, os.stat_result]] = {}

    def locate(folder: Path) -> tuple[Path, os.stat_result]:
        jsonl = session_jsonl(folder)
        if jsonl is None:
            raise ValueError("no session JSONL in the folder")
        return jsonl, jsonl.stat()

    def weigh(pair: tuple[Path, str]) -> int:
        found = locate(pair[0])
        located[pair[0]] = found
        return found[1].st_size

    def read(pair: tuple[Path, str]) -> _Read:
        found = located.pop(pair[0], None) or locate(pair[0])
        return _read_folder(found, known.get(pair[1]))

    for chunk in parallel.chunks(folders, _CHUNK):
        rels = [f"{folder.parent.name}/{folder.name}" for folder in chunk]
        answers = parallel.map_reads(read, list(zip(chunk, rels, strict=True)), weigh=weigh)
        for folder, rel, answer in zip(chunk, rels, answers, strict=True):
            seen.add(rel)
            rep.folders += 1
            try:
                _write_one(conn, root, folder, rel, known.get(rel), answer.get(), rep, keys)
            except (OSError, ValueError, sqlite3.Error, RecursionError) as exc:
                # R10: one bad folder is named and the batch carries on.
                rep.failed.append((rel, f"{type(exc).__name__}: {exc}"))
    for rel, (sid, _size, _mtime) in known.items():
        if rel not in seen:
            _drop_session(conn, sid)
            rep.removed += 1


# Folders handed to the read pool at a time; the main thread writes each
# chunk's answers before the next is read.
_CHUNK = 256


def _drop_session(conn: sqlite3.Connection, sid: int) -> None:
    conn.execute(
        "DELETE FROM msg WHERE rowid IN (SELECT id FROM message WHERE session_id = ?)", (sid,)
    )
    conn.execute("DELETE FROM message WHERE session_id = ?", (sid,))
    conn.execute("DELETE FROM session WHERE id = ?", (sid,))


def _write_one(
    conn: sqlite3.Connection,
    root: SearchRoot,
    folder: Path,
    rel: str,
    previous: tuple[int, int, int] | None,
    answer: _Read,
    rep: RootReport,
    keys: _CatalogKeys | None,
) -> None:
    session = answer.session
    if session is None or answer.full_hash is None:
        rep.unchanged += 1
        return
    key = session.key
    if keys is not None:
        key = keys.key(answer.full_hash, session.uuid) or key
    with conn:
        if previous is not None:
            _drop_session(conn, previous[0])
        cursor = conn.execute(
            "INSERT INTO session (machine, folder, label, uuid, day, first_ts, key, title,"
            " hidden, size, mtime_ns) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                root.machine,
                rel,
                folder.parent.name,
                session.uuid,
                _folder_day(folder, session.first_ts),
                session.first_ts,
                key,
                session.title,
                int(session.hidden),
                answer.size,
                answer.mtime_ns,
            ),
        )
        sid = cursor.lastrowid
        rows: list[tuple[str, str, str]] = []
        if session.title:
            rows.append(("title", session.first_ts or "", session.title))
        rows.extend(session.messages)
        for role, ts, text in rows:
            mid = conn.execute("INSERT INTO message (session_id) VALUES (?)", (sid,)).lastrowid
            conn.execute(
                "INSERT INTO msg (rowid, text, role, ts) VALUES (?, ?, ?, ?)",
                (mid, text, role, ts),
            )
    rep.read += 1


# ---------------------------------------------------------------------------
# Query
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Query:
    words: tuple[str, ...]
    raw_fts: bool = False
    # Show messages, and not the sessions that hold them.
    messages: bool = False
    machine: str | None = None
    project: str | None = None
    # A machine whose sessions are left out: another index answers for it.
    without: str | None = None
    include_hidden: bool = False
    limit: int = 20
    # Secrets are taken out of what is shown: on for an answer that leaves the machine.
    mask: bool = False
    # Whether a session's first timestamp is inside the --since/--until window.
    # The CLI passes its own `in_window` (R9: one window definition).
    keep: Callable[[str | None], bool] = lambda _first: True


@dataclass(frozen=True)
class SessionHit:
    machine: str
    label: str
    day: str | None
    key: str
    title: str | None
    hidden: bool
    matches: int
    snippet: str
    # Lower is better, as SQLite's own rank is.
    rank: float


@dataclass(frozen=True)
class MessageHit:
    machine: str
    label: str
    day: str | None
    key: str
    hidden: bool
    role: str
    ts: str
    snippet: str
    rank: float


@dataclass(frozen=True)
class StaleRoot:
    machine: str
    status: str
    last_ok: str | None


def match_expression(query: Query) -> str:
    """The FTS5 MATCH text for one message: every plain word required."""
    if query.raw_fts:
        return " ".join(query.words)
    return " ".join(_phrases(query))


# One project carries a different label on each machine, because a label is
# built from the project's path there (`Scaffoldings-fifty-shades-of-dotfiles`
# on one, `winadmin-fifty-shades-of-dotfiles` on another; measured 10 Dec 2026).
# So `--project NAME` matches a label equal to NAME or ending in `-NAME`, with
# LIKE's wildcards in NAME matched as text.
_PROJECT_CLAUSE = "(s.label = ? OR s.label LIKE ? ESCAPE '\\')"


def _project_params(name: str) -> list[object]:
    escaped = name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return [name, "%-" + escaped]


def matching_labels(conn: sqlite3.Connection, name: str) -> list[str]:
    """Every indexed label `--project NAME` matches, sorted."""
    sql = f"SELECT DISTINCT s.label FROM session s WHERE {_PROJECT_CLAUSE} ORDER BY 1"
    rows = _run(conn, sql, _project_params(name))
    return [str(r[0]) for r in rows]


def _filters(query: Query) -> tuple[str, list[object]]:
    clauses: list[str] = []
    params: list[object] = []
    if query.machine is not None:
        clauses.append("s.machine = ?")
        params.append(query.machine)
    if query.without is not None:
        clauses.append("s.machine != ?")
        params.append(query.without)
    if query.project is not None:
        clauses.append(_PROJECT_CLAUSE)
        params.extend(_project_params(query.project))
    if not query.include_hidden:
        clauses.append("s.hidden = 0")
    return ("".join(f" AND {c}" for c in clauses), params)


def open_index(config: Config) -> sqlite3.Connection:
    path = index_path(config)
    if not path.is_file():
        raise NoIndex("no search index yet: run `ccw search --update` first")
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def _run(conn: sqlite3.Connection, sql: str, params: Sequence[object]) -> list[tuple[object, ...]]:
    try:
        return conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc) or "busy" in str(exc):
            raise Busy(
                "the search index is busy (an update is writing it); try again in a moment"
            ) from exc
        raise SearchError(f"search words not understood: {exc}") from exc


def _clean(text: object) -> str:
    return " ".join(str(text).split())


def _phrases(query: Query) -> list[str]:
    """One FTS5 phrase per argument, quoted so punctuation and FTS keywords
    are matched as text. The shell already groups a quoted phrase into one
    argument, so `ccw search "clean-up of check 4"` asks for those words in
    that order, and `ccw search zebra hay` for both words anywhere.

    Measured 10 Dec 2026 on the real index: splitting a quoted phrase into
    loose words let long sessions full of "of" and "4" outrank the one
    session that holds the phrase."""
    # An argument with no letter or digit (`?`, `&`, a dash) holds no FTS5
    # token, so as its own phrase it would match nothing and empty every
    # session search; it is dropped, as the tokenizer drops it inside a word.
    kept = [" ".join(w.split()) for w in query.words if any(c.isalnum() for c in w)]
    if not kept:
        raise SearchError("nothing to search for: give at least one word with a letter or digit")
    return ['"' + w.replace('"', '""') + '"' for w in kept]


# The ids are bound as one JSON list. The `+` keeps SQLite from running the whole search
# again for each id, which made every result shown cost as much as the search itself.
_AMONG = "IN (SELECT value FROM json_each(?))"


def _best_messages(
    conn: sqlite3.Connection, expression: str, sids: Sequence[int]
) -> dict[int, int]:
    """For each session, its message that answers `expression` best."""
    rows = _run(
        conn,
        "SELECT m.session_id, msg.rank, msg.rowid FROM msg JOIN message m ON m.id = msg.rowid"
        f" WHERE msg MATCH ? AND +m.session_id {_AMONG}",
        [expression, json.dumps(list(sids))],
    )
    best: dict[int, tuple[float, int]] = {}
    for row in rows:
        sid = int(cast(int, row[0]))
        this = (float(cast(float, row[1])), int(cast(int, row[2])))
        if sid not in best or this < best[sid]:
            best[sid] = this
    return {sid: mid for sid, (_rank, mid) in best.items()}


def _masked_snippet(text: str, expression: str) -> str | None:
    """The snippet of `text` with its secrets taken out, or None when it holds none.

    The whole message is looked at, never the snippet: a secret cut by the snippet's edge
    no longer looks like one. The rest is cut by the same SQLite function as always."""
    safe = share.mask_secrets(text)
    if safe == text:
        return None
    with contextlib.closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript(_MSG_TABLE)
        conn.execute("INSERT INTO msg (text) VALUES (?)", (safe,))
        row = conn.execute(f"SELECT {_SNIPPET} FROM msg WHERE msg MATCH ?", (expression,))
        found = row.fetchone()
    return str(found[0]) if found else "(what matched is a secret, and is not shown)"


def _snippets(
    conn: sqlite3.Connection, expression: str, ids: Sequence[int], *, mask: bool
) -> dict[int, str]:
    """The snippet of each message in `ids`."""
    among = json.dumps(list(ids))
    rows = _run(
        conn,
        f"SELECT msg.rowid, {_SNIPPET} FROM msg WHERE msg MATCH ? AND +msg.rowid {_AMONG}",
        [expression, among],
    )
    found = {int(cast(int, row[0])): str(row[1]) for row in rows}
    if mask:
        for mid in found:
            text = conn.execute("SELECT text FROM msg WHERE rowid = ?", (mid,)).fetchone()[0]
            safe = _masked_snippet(str(text), expression)
            if safe is not None:
                found[mid] = safe
    return {mid: _clean(text) for mid, text in found.items()}


def find_sessions(conn: sqlite3.Connection, query: Query) -> tuple[list[SessionHit], int]:
    """Session-level hits, best first, and how many sessions matched in all.

    Plain words: a session matches when EVERY word appears somewhere in it,
    not necessarily in one message (a prompt and its reply together answer a
    question). `--fts` text is one expression, matched per message."""
    where, params = _filters(query)
    expressions = [" ".join(query.words)] if query.raw_fts else _phrases(query)
    found: dict[int, tuple[int, float, str | None]] | None = None
    for expression in expressions:
        rows = _run(
            conn,
            "SELECT m.session_id, count(*), min(msg.rank), s.first_ts FROM msg"
            " JOIN message m ON m.id = msg.rowid JOIN session s ON s.id = m.session_id"
            f" WHERE msg MATCH ?{where} GROUP BY m.session_id",
            [expression, *params],
        )
        this = {
            int(cast(int, r[0])): (
                int(cast(int, r[1])),
                float(cast(float, r[2])),
                cast(str | None, r[3]),
            )
            for r in rows
        }
        if found is None:
            found = this
        else:
            found = {
                sid: (found[sid][0] + c, found[sid][1] + rank, first)
                for sid, (c, rank, first) in this.items()
                if sid in found
            }
    ranked = sorted(
        (
            (rank, sid, count)
            for sid, (count, rank, first) in (found or {}).items()
            if query.keep(first)
        ),
    )
    snippet_expression = " OR ".join(expressions)
    shown = ranked[: query.limit]
    best = _best_messages(conn, snippet_expression, [sid for _rank, sid, _count in shown])
    snippets = _snippets(conn, snippet_expression, list(best.values()), mask=query.mask)
    hits: list[SessionHit] = []
    for rank, sid, count in shown:
        meta = conn.execute(
            "SELECT machine, label, day, key, title, hidden FROM session WHERE id = ?", (sid,)
        ).fetchone()
        title = cast(str | None, meta[4])
        hits.append(
            SessionHit(
                machine=str(meta[0]),
                label=str(meta[1]),
                day=cast(str | None, meta[2]),
                key=str(meta[3]),
                title=share.mask_secrets(title) if query.mask and title else title,
                hidden=bool(meta[5]),
                matches=count,
                snippet=snippets.get(best.get(sid, -1), ""),
                rank=rank,
            )
        )
    return hits, len(ranked)


def find_messages(conn: sqlite3.Connection, query: Query) -> tuple[list[MessageHit], int]:
    """Message-level hits, best first, and how many messages matched in all."""
    expression = match_expression(query)
    where, params = _filters(query)
    rows = _run(
        conn,
        "SELECT s.machine, s.label, s.day, s.key, s.hidden, msg.role, msg.ts,"
        " msg.rowid, s.first_ts, msg.rank FROM msg JOIN message m ON m.id = msg.rowid"
        f" JOIN session s ON s.id = m.session_id WHERE msg MATCH ?{where}"
        " AND msg.role != 'title' ORDER BY msg.rank",
        [expression, *params],
    )
    rows = [r for r in rows if query.keep(cast(str | None, r[8]))]
    shown = rows[: query.limit]
    ids = [int(cast(int, r[7])) for r in shown]
    snippets = _snippets(conn, expression, ids, mask=query.mask)
    hits = [
        MessageHit(
            machine=str(r[0]),
            label=str(r[1]),
            day=cast(str | None, r[2]),
            key=str(r[3]),
            hidden=bool(r[4]),
            role=str(r[5]),
            ts=str(r[6]),
            snippet=snippets[mid],
            rank=float(cast(float, r[9])),
        )
        for r, mid in zip(shown, ids, strict=True)
    ]
    return hits, len(rows)


def stale_roots(conn: sqlite3.Connection, config: Config) -> list[StaleRoot]:
    """Configured roots whose last update did not read them, or that were never read."""
    seen = {
        str(r[0]): (str(r[1] or ""), cast(str | None, r[2]))
        for r in conn.execute("SELECT machine, status, last_ok FROM root")
    }
    stale: list[StaleRoot] = []
    for root in roots_of(config):
        if root.machine == config.ask_machine:
            continue
        status, last_ok = seen.get(root.machine, ("never-updated", None))
        if status != "ok":
            stale.append(StaleRoot(root.machine, status, last_ok))
    return stale


# Why a root's last update did not read it, in words, for the footer.
_STALE_WHY = {
    "sweep-running": "skipped while its sweep or build ran",
    "not-reachable": "its archive was not reachable",
    "never-updated": "no update has run since it was added",
}


def _stale_note(stale: StaleRoot) -> str:
    """One plain footer line for a root the last update did not read
    (wording asked for by cc-warehouse-main, 10 Dec 2026)."""
    why = _STALE_WHY.get(stale.status, stale.status.replace("-", " "))
    if not stale.last_ok:
        return f"not indexed yet ({why})"
    return f"hits date from {local_time(stale.last_ok)}; at the last update, {why}"


def _one_line(text: str, limit: int = 80) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 3] + "..."


@dataclass(frozen=True)
class Row:
    """One result as it is shown, and its rank among the others."""

    rank: float
    machine: str
    text: str
    snippet: str


@dataclass(frozen=True)
class Found:
    """One search's whole answer, from this index or from another machine's (#11540)."""

    rows: tuple[Row, ...]
    total: int
    labels: tuple[str, ...] = ()
    # (machine, what to know about it)
    notes: tuple[tuple[str, str], ...] = ()
    left_out: int = 0

    def as_row(self) -> dict[str, object]:
        return {
            "rows": [[one.rank, one.machine, one.text, one.snippet] for one in self.rows],
            "total": self.total,
            "labels": list(self.labels),
            "notes": [list(one) for one in self.notes],
        }


def _session_row(hit: SessionHit) -> Row:
    hidden = " [hidden]" if hit.hidden else ""
    title = f"  {_one_line(hit.title)}" if hit.title else ""
    many = "es" if hit.matches != 1 else ""
    text = (
        f"{hit.label}  {hit.day or '?'}  s:{hit.key}{hidden}  ({hit.matches} match{many}){title}"
    )
    return Row(hit.rank, hit.machine, text, _one_line(hit.snippet, 160))


def _message_row(hit: MessageHit) -> Row:
    hidden = " [hidden]" if hit.hidden else ""
    text = (
        f"{hit.label}  {hit.day or '?'}  s:{hit.key}{hidden}  {hit.role}  {local_time(hit.ts)}"
    )
    return Row(hit.rank, hit.machine, text, _one_line(hit.snippet, 160))


def look(config: Config, query: Query) -> Found:
    """Search this machine's index."""
    with contextlib.closing(open_index(config)) as conn:
        if query.messages:
            messages, total = find_messages(conn, query)
            rows = [_message_row(hit) for hit in messages]
        else:
            sessions, total = find_sessions(conn, query)
            rows = [_session_row(hit) for hit in sessions]
        labels = matching_labels(conn, query.project) if query.project is not None else []
        notes = [(one.machine, _stale_note(one)) for one in stale_roots(conn, config)]
    return Found(tuple(rows), total, tuple(labels), tuple(notes))


def local_time(stamp: str | None) -> str:
    """An ISO timestamp as this machine's local 12-hour time and date."""
    if not stamp:
        return "unknown"
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return stamp
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    local = moment.astimezone()
    return local.strftime("%-I:%M %p %-d %b %Y")
