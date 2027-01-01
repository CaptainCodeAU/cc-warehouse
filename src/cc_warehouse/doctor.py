"""ccw doctor: is capture actually working, and if not, since when.

Ticket 23, slice 23c. DESIGN section 7 (`ccw doctor` row) and section 15 entry
"`ccw doctor`, AND WHY IT IS A VERB".

THE FAILURE THIS EXISTS FOR. Capture stopped on 2026-07-24 and nobody found out
for ten days. Every link an operator would check looked healthy: the plugin was
enabled, its cached files matched what its repo held, and the CLI it delegated to
existed and still exposed the verb being called. The break was one layer below
all of that, and the wrapper discarded the child's non-zero exit.

Nothing in the product could have said so. `ccw status` reads the catalog, so a
hook that never runs writes no row and raises no error; silence and idleness are
the same shape. The question "is the machinery working" had no owner.

READ-ONLY BY CONSTRUCTION, which is not a nicety here: doctor runs when things
are broken, so it must not materialise a warehouse that was never there. It
opens the catalog read-only and never through catalog.open_catalog, whose
docstring says "creating if needed".
"""

import json
import os
import re
import shutil
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import BinaryIO, cast

import cc_warehouse
from cc_warehouse import (
    archive,
    build,
    buildinfo,
    parallel,
    parser,
    reconcile,
    registry,
    sending,
    status,
    store,
    sweep,
)
from cc_warehouse.config import Config, layout_problem

# How far behind the rest of the corpus a session may fall before it counts as
# missed rather than merely pending.
_OVERDUE_SECONDS = 24 * 60 * 60

# Ticket 34: how long a just-captured folder gets before a missing render file
# counts as a real problem rather than "still queued". Covers the live hook's
# own single-session detached render child, which holds no lock at all, so
# `_BATCH_LOCK_NAMES` below cannot see it. Deliberately short: a normal
# single-session render finishes in well under a minute; this is headroom for
# process-start jitter, not a render budget. The much longer bulk-batch case
# (hundreds of sessions queued behind `ccw sweep`'s call to `build.build()`,
# measured 2026-09-01 at over 7 minutes for one item) is NOT covered by this
# window on purpose -- it is covered by the lock check instead, which lasts
# exactly as long as the batch actually takes rather than guessing a number.
_PENDING_GRACE_SECONDS = 120

# The lock names every batch writer acquires for its entire run: `sweep.py`
# (`_SWEEP_LOCK`), `build.py` (`_BUILD_LOCK`) and, since W-20260929-A62,
# `import_tree.py` (`_IMPORT_LOCK`), `migrate.py` (`_MIGRATE_LOCK`),
# `relocate.py` (`RELOCATE_LOCK`) and `archive.py` (`ARCHIVE_LOCK`), each of
# which also writes a JSONL before its manifest. Repeated here as literals
# rather than importing private module constants across a peer boundary: the
# shared truth this module actually depends on is store.py's lock file FORMAT
# (`lock_is_held`), not each writer's own naming choice. This comment used to
# say a test pinned the names and none did (found 2026-09-29); now
# tests/test_doctor.py::test_doctor_knows_every_batch_lock_the_code_takes
# resolves every `store.acquire_lock` call site in src and fails on a name
# missing here.
_BATCH_LOCK_NAMES = ("sweep", "build", "import", "migrate", "relocate", "archive", "ended")

# A hook that mentions either console script is ours; the plugin wrapper and a
# settings.json entry both end up as a command string containing one of these.
_OUR_COMMANDS = ("ccw", "cc-warehouse")

# A hook wrapper is a small script. Anything larger is not one, and reading it
# would turn a diagnosis into an unbounded file read.
_WRAPPER_READ_LIMIT = 64 * 1024

# Ticket 31.5: how many of the MOST RECENT archive folders to verify. A desync from an
# in-flight capture failure shows up in sessions just captured, not one archived months
# ago, so a small bounded sample catches the failure mode `verify_folder` exists for
# without reintroducing the O(everything) cost ticket 31 exists to remove elsewhere. An
# older, long-standing desync outside the sample is NOT caught here -- `ccw archive
# --verify` over the full tree is still the complete answer, run by hand or by the
# weekly job (deliberate scope decision, recorded rather than defaulting to "check
# everything").
_DESYNC_SAMPLE = 25

# W-20260929-A74: says on the desync line which depth ran, so nobody reads a
# clean doctor as "every byte was hashed". The full check is `ccw repair`.
_QUICK_NOTE = "(quick check: present and right size; ccw repair checks hashes)"

# Ticket 37 Part B: how far back to look in logs/capture.jsonl for a
# companions-started/companions-done pairing. Matches the "bounded window"
# posture ticket 42's own proposal #5 uses for the planned capture.jsonl
# reconciliation check (7-14 days). The narrow end, deliberately: this check
# exists to catch a CURRENTLY stuck child, not to audit history.
_COMPANIONS_WINDOW = timedelta(days=7)

# How long a started-but-not-yet-done companions child gets before it counts
# as stalled rather than merely still running. Generous margin over the
# largest real elapsed time measured for the SYNCHRONOUS version of this same
# work (4,331 ms, measured 2026-09-09) plus the detached child's own
# config-load and catalog-open overhead -- the same "still running vs
# actually stuck" distinction _PENDING_GRACE_SECONDS makes for the render
# child, just a wider margin because this child also copies more bytes.
_COMPANIONS_GRACE_SECONDS = 300

# Ticket 42 #6: how long a session's last activity may sit with no
# `ccw-hook.log` "started" line before that absence counts as a genuine
# dispatch gap rather than "the session only just ended". Short on purpose --
# this asks "did Claude Code even try to invoke our hook", a much faster
# question than _overdue's "is it captured", which gives sweep/render a full
# 24h before flagging anything.
_DISPATCH_GRACE_SECONDS = 15 * 60

# How far back a session's last activity may reach before an absent dispatch
# stops being surfaced here at all. Same bounded-recency posture as
# `_COMPANIONS_WINDOW`: this line exists to catch a CURRENTLY recurring gap
# (ticket 41 Finding 4), not to audit history -- `ccw reconcile` is the
# permanent record for an old, already-known loss.
_DISPATCH_WINDOW = timedelta(days=7)


# W-20260929-A105: how long a `started` line in ccw-hook.log may go unanswered
# before the run counts as dead rather than still running. The plugin's
# hooks.json gives the SessionEnd hook 45 s; this is that plus a margin.
_HOOK_GRACE_SECONDS = 120


@dataclass(frozen=True)
class Check:
    """One diagnosis. `blocking` marks the ones that decide the exit code, so a
    figure can be reported without being an alarm."""

    name: str
    ok: bool
    detail: str
    blocking: bool = True


@dataclass(frozen=True)
class Report:
    checks: tuple[Check, ...]

    @property
    def ok(self) -> bool:
        return all(check.ok for check in self.checks if check.blocking)


def install_mode(module_file: Path) -> str:
    """`frozen` or `editable`, from where the code was ACTUALLY loaded.

    `pyproject.toml` can pin the mode, but a pin is a REQUEST: advisory, honoured
    only by the operator's own shell functions, inert on another machine, and
    overridable by an explicit flag. It says what should be installed, never what
    is. This says what is running.

    THE IMPORT PATH RATHER THAN PEP 610, deliberately. `direct_url.json` is the
    standard record of how a distribution was installed, and it is the right
    answer to a different question; it also sits four levels down under a
    version-stamped `.dist-info`, so a lookup can MISS. A miss returns nothing,
    nothing reads as "no editable flag", and that reads as FROZEN, which is the
    dangerous wrong answer delivered silently. I shipped exactly that bug in a
    documented command on 2026-08-03 and it printed empty for an hour without
    anyone noticing. `__file__` cannot miss.
    """
    parts = set(module_file.parts)
    return "frozen" if {"site-packages", "dist-packages"} & parts else "editable"


def install_detail(
    mode: str, module: Path, info: buildinfo.BuildInfo | None, version: str
) -> str:
    """The `install` line's text: the mode, where the code loaded from, and for a
    frozen install which build it is (#8550). Two machines both said 0.1.4 on
    28 Nov 2026, 188 commits apart; naming the build makes that visible here.

    An editable checkout runs whatever src/ holds now, so no stamp describes it
    and a stale one from an earlier build is not read. A frozen build with no
    stamp is "unknown", never "release"."""
    if mode == "editable":
        return f"{mode}: running from {module}  <- edits to this checkout ARE the capture path"
    text = f"{mode}: running from {module}; build: {buildinfo.summary(info, version)}"
    if info is not None and not buildinfo.is_release(info, version):
        text += "  <- not a release build"
    return text


_SCRIPT_SUFFIXES = {".py", ".sh", ".ts", ".js"}


def _script_tokens(command: str, plugin_root: Path | None) -> list[Path]:
    """Every token in a hook command that NAMES a script file, with
    `${CLAUDE_PLUGIN_ROOT}` resolved. Existence is deliberately not checked here:
    callers need to tell "names no script" apart from "names one that is gone",
    and those are different diagnoses with different repairs."""
    found: list[Path] = []
    for token in command.split():
        if plugin_root is not None:
            token = token.replace("${CLAUDE_PLUGIN_ROOT}", str(plugin_root))
        candidate = Path(token)
        if candidate.suffix in _SCRIPT_SUFFIXES:
            found.append(candidate)
    return found


def _mentions_ccw(command: str, plugin_root: Path | None) -> bool:
    """Whether this hook command runs OUR capture, following one level of wrapper.

    A plugin registers its hook as `python3 ${CLAUDE_PLUGIN_ROOT}/hooks/ccw-hook.py`,
    so the word `ccw` can be absent from the command entirely while the script it
    names calls nothing else. Matching only the command string reported NO HOOK
    REGISTERED while capture worked, and an instrument that cries wolf is ignored,
    which is the same as not having one.

    ONE level, and only files that already exist: this is a diagnosis, not an
    interpreter, and it must stay read-only and bounded (F9).
    """
    scripts = _script_tokens(command, plugin_root)
    # A COMMAND THAT NAMES A SCRIPT IS A CLAIM THAT THE SCRIPT IS THERE, and this
    # check runs before the string match on purpose. Until 2026-09-07 the string
    # match came first and returned as soon as the command contained "ccw" - which
    # our own registration does, in the FILENAME of
    # `python3 ${CLAUDE_PLUGIN_ROOT}/hooks/ccw-hook.py` - so the is_file() test
    # below was never reached for the one command shape that matters most. The
    # plugin runs from a CACHED clone that can simply be deleted, and doctor went
    # on printing `ok hook` for a plugin root that did not exist: a false green in
    # the tool whose whole job is to stop a broken thing looking healthy, and the
    # same shape 0.1.2 fixed one instance of. Found by the fifty-shades-of-dotfiles
    # session red-teaming its own watcher.
    # NARROW ON PURPOSE: this only bites when the command actually NAMES a script.
    # A bare `ccw hook` in settings.json names no path at all, because the command
    # resolves from PATH, and the string match below exists precisely to accept
    # that form. Requiring a file unconditionally would break it (pinned by
    # test_a_bare_ccw_hook_command_is_still_accepted).
    if scripts and not any(candidate.is_file() for candidate in scripts):
        return False
    if any(name in command for name in _OUR_COMMANDS):
        return True
    for candidate in scripts:
        if not candidate.is_file():
            continue
        try:
            # R1 (as amended): size here is a RESOURCE BOUND, never identity and
            # never a version ordering. Nothing about this file is decided by how
            # big it is; the comparison only refuses to slurp something that is
            # not a hook wrapper, so a diagnosis cannot be turned into an
            # unbounded read by a path that happens to end in .py. Identity in
            # this function is decided by the CONTENT that follows (F1/F4).
            if candidate.stat().st_size > _WRAPPER_READ_LIMIT:
                continue
            body = candidate.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if any(name in body for name in _OUR_COMMANDS):
            return True
    return False


def _hooks_with_missing_scripts(
    where: Path,
) -> list[tuple[str, str, str | None]]:
    """SessionEnd hooks that LOOK like ours by name but whose script file is gone.

    Exists so the failure DETAIL can tell two different problems apart. "Registered
    but its file is missing" is repaired by a plugin update or reinstall; "nothing
    is registered at all" is repaired by registering a hook. Reporting the first as
    the second sends the reader to the wrong repair, which on this machine means
    hunting a configuration that is already correct while capture stays dead.

    Returns (command, the first missing script path, the hook source) per hook."""
    found: list[tuple[str, str, str | None]] = []
    for command, root, hook_source in _hook_commands(where):
        if not any(name in command for name in _OUR_COMMANDS):
            continue
        scripts = _script_tokens(command, root)
        if scripts and not any(candidate.is_file() for candidate in scripts):
            found.append((command, str(scripts[0]), hook_source))
    return found


def _enabled_plugins(home: Path) -> dict[str, bool]:
    """The `plugin@marketplace` keys Claude Code has explicitly enabled or
    disabled, from `~/.claude/settings.json`'s `enabledPlugins`.

    Best-effort: a missing or unreadable settings file yields an empty map, so
    `_hook_commands` then treats every plugin-sourced hook as unconfirmed
    (excluded) rather than guessing. That is the safe default here: doctor's
    whole purpose is to not claim capture works when it might not."""
    path = home / ".claude" / "settings.json"
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(loaded, dict):
        return {}
    enabled = cast(dict[str, object], loaded).get("enabledPlugins")
    if not isinstance(enabled, dict):
        return {}
    return {k: v is True for k, v in cast(dict[str, object], enabled).items()}


def _hook_commands(home: Path) -> list[tuple[str, Path | None, str | None]]:
    """Every SessionEnd hook command Claude Code would ACTUALLY run, paired
    with its plugin root and a human-readable `plugin@marketplace` source
    label (None for a non-plugin, settings.json-level hook).

    Both places a capture hook can legitimately live: settings files, and an
    installed plugin's hooks.json. Checking only settings.json would report "no
    hook" for a correctly installed PLUGIN, which is exactly how ticket 24
    delivers it. The plugin root travels alongside so `${CLAUDE_PLUGIN_ROOT}` can
    be resolved.

    SCOPED TO SessionEnd, deliberately. This used to walk every event key in
    `hooks{}` and let `diagnose()` label whatever it found FIRST as "the
    SessionEnd capture hook" -- so an unrelated SessionStart command that merely
    CONTAINS "ccw" (a monitoring script named `ccw-watch`, say) outranked the
    real plugin-registered SessionEnd hook, because settings.json is scanned
    before plugin hooks.json. Doctor would then say "ok" for the wrong hook,
    which survives the real one being removed entirely (found 2026-08-18).

    ALSO GATED ON `enabledPlugins` (found 2026-08-23, a real mistake made while
    building ticket 24.7): a plugin's cache directory can outlive its removal
    from Claude Code entirely. `claude-transcript-exporter@gz-claude-code-
    plugins` was retired when ticket 28.19 moved capture into
    `cc-capture@cc-warehouse`, but its OLD cached hooks.json could still sit on
    disk, glob-matched here, a perfectly ordinary-looking hooks.json. Without
    this check doctor would report a hook Claude Code will never invoke. A
    plugin-sourced candidate only counts when `enabledPlugins` says `true` for
    its exact `plugin@marketplace` key; absent or `false` both exclude it. A
    non-plugin (settings.json-level) command is unaffected: it needs no
    enablement key to be real.
    """
    found: list[tuple[str, Path | None, str | None]] = []
    candidates = [home / ".claude" / "settings.json", home / ".claude" / "settings.local.json"]
    cache = home / ".claude" / "plugins" / "cache"
    if cache.is_dir():
        candidates.extend(sorted(cache.glob("*/*/*/hooks/hooks.json")))
    enabled = _enabled_plugins(home)
    for path in candidates:
        if not path.is_file():
            continue
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(loaded, dict):
            continue
        hooks = cast(dict[str, object], loaded).get("hooks")
        if not isinstance(hooks, dict):
            continue
        groups = cast(dict[str, object], hooks).get("SessionEnd")
        if not isinstance(groups, list):
            continue
        is_plugin = path.parent.name == "hooks"
        source: str | None = None
        if is_plugin:
            # cache/<marketplace>/<plugin>/<version>/hooks/hooks.json
            marketplace = path.parent.parent.parent.parent.name
            plugin_name = path.parent.parent.parent.name
            source = f"{plugin_name}@{marketplace}"
            if not enabled.get(source, False):
                continue
        root = path.parent.parent if is_plugin else None
        for group in cast(list[object], groups):
            if not isinstance(group, dict):
                continue
            inner = cast(dict[str, object], group).get("hooks")
            if not isinstance(inner, list):
                continue
            for hook in cast(list[object], inner):
                if isinstance(hook, dict):
                    command = cast(dict[str, object], hook).get("command")
                    if isinstance(command, str):
                        found.append((command, root, source))
    return found


def _last_capture(root: Path) -> str | None:
    """When capture last ran, from the catalog, WITHOUT creating it.

    None means it has never run: no catalog, or no capture_event rows. That
    distinction is the whole point of this check. On 2026-07-24 the failure
    looked like "fired, but not recently" and was in fact "never fired here".
    """
    path = root / "catalog.sqlite"
    if not path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        row = cast(
            tuple[str | None] | None,
            conn.execute("SELECT MAX(at) FROM capture_event").fetchone(),
        )
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    return row[0] if row and row[0] else None


# How much of a transcript's end `_last_activity` reads first, and the longest
# first line it reads to learn the file's shape. Beyond either it reads more, or
# parses the whole file: never a different answer, only a slower one.
_TAIL_BYTES = 64 * 1024
_HEAD_BYTES = 4 * 1024 * 1024


def _last_activity(path: Path) -> str | None:
    """The payload's own final timestamp (R12), never a file mtime.

    `parser.parse_session(...).last_ts`, read from the END of the file (engage
    #12800, 24 Dec 2026). Parsing 140 uncaptured transcripts (1,077 MB) in full,
    twice per run, for this one value was 97% of doctor's cost: 70 s of
    processor time, so the start hook's check never got an answer. The parser
    stays the definition: a file that is not plainly one entry per line goes to
    it whole, and tests/test_doctor_light.py compares the two."""
    try:
        with path.open("rb") as handle:
            if _is_plain_jsonl(handle.readline(_HEAD_BYTES)):
                return _last_stamp(handle)
        return parser.parse_session(path.read_bytes()).last_ts
    except (OSError, ValueError):
        return None


def _is_plain_jsonl(head: bytes) -> bool:
    """Is this first line a whole JSON object of its own, and not a `loglines`
    document? Then the parser reads the file line by line, and so may we."""
    try:
        first: object = json.loads(head.decode("utf-8-sig", errors="replace"))
    except (ValueError, RecursionError):
        return False
    return isinstance(first, dict) and "loglines" not in first


def _last_stamp(handle: BinaryIO) -> str | None:
    """The last entry's non-empty `timestamp`, reading backwards from the end in
    a window that grows until it finds one or holds the whole file."""
    size = handle.seek(0, os.SEEK_END)
    window = _TAIL_BYTES
    while True:
        start = max(0, size - window)
        handle.seek(start)
        tail = handle.read(size - start)
        if start:
            # The first line in the window is cut: leave it for a wider one.
            tail = tail.partition(b"\n")[2]
        for raw in reversed(tail.split(b"\n")):
            # `splitlines`, because the parser's lines are its lines.
            for line in reversed(raw.decode("utf-8", errors="replace").splitlines()):
                try:
                    entry: object = json.loads(line.strip().removeprefix("\ufeff"))
                except (ValueError, RecursionError):
                    continue
                if isinstance(entry, dict):
                    stamp = cast("dict[str, object]", entry).get("timestamp")
                    if isinstance(stamp, str) and stamp:
                        return stamp
        if not start:
            return None
        window *= 8


def _json_object(line: str) -> dict[str, object] | None:
    """One capture.jsonl line as a JSON object, or None when it is not one.

    Every log reader here goes through this: a line that parses as a string or
    a list used to reach `record.get` and make doctor raise (found 2026-11-28 by
    the share-away tests, in 6 readers at once)."""
    try:
        loaded: object = json.loads(line)
    except (json.JSONDecodeError, ValueError):
        return None
    return cast("dict[str, object]", loaded) if isinstance(loaded, dict) else None


def _moment(stamp: str | None) -> datetime | None:
    """An ISO payload timestamp as an aware datetime, or None if unusable."""
    if not stamp:
        return None
    try:
        parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _folder_moment(name: str) -> datetime | None:
    """The session start encoded in an archive folder name, `YYYYMMDD-HHMMSS+ZZZZ_<uuid>`.

    Payload-derived (archive.py builds it from the payload's first timestamp in
    the pinned zone), so it is a legitimate R12 source and costs only the
    directory listing this function already does.
    """
    stamp = name.partition("_")[0]
    match = re.match(r"^(\d{8})-(\d{6})([+-]\d{4})$", stamp)
    if not match:
        return None
    try:
        return datetime.strptime("".join(match.groups()), "%Y%m%d%H%M%S%z")
    except ValueError:
        return None


@dataclass(frozen=True)
class _Recent:
    """One head in the recency sample: where its folder should be, and when the
    catalog says it was captured (wall-clock, for the pending grace only).
    `known` is what doctor's QUICK verify needs from the catalog instead of
    opening the payload (W-20260929-A74)."""

    folder: Path
    captured_at: str | None
    payload_hash: str | None = None
    short: str | None = None
    known: archive.KnownPayload | None = None


@dataclass(frozen=True)
class _CatalogIndex:
    """What doctor asks the catalog instead of the archive tree (ticket 44b).

    THE WHOLE REASON THIS EXISTS. Doctor used to answer "which sessions are
    archived" by listing every label directory and every session folder, three
    times per run, plus `status.uncaptured_gap`'s own walk and one file open per
    folder for the two coverage lines: 292,286 filesystem calls under
    archive_root on the real tree (measured 2026-09-28, 33.7 s on local disk).
    With archive_root on a network share at 3 ms per stat that is 15 to 40
    minutes at every SessionStart, against a 55 s hook budget.

    The catalog is the archive's index (DESIGN 15, archive-first: "the catalog
    becomes a disposable index"), rebuilt from the tree by `ccw reindex`, and on
    real data its session_uuid set was byte-for-byte the walk's (31,112 = 31,112,
    0 either way). So it answers the SET question. The recency sample's 25
    folders are still verified on disk (`desync_detail`), and that verify is the
    honesty control on the catalog: a row whose folder is missing is a FAIL, not
    a skip. R12 holds throughout: `newest_start` and the sample order come from
    payload `first_ts`, never mtime.
    """

    archived: frozenset[str]
    newest_start: datetime | None
    recent: tuple[_Recent, ...]


def _catalog_index(
    config: Config, limit: int, also: frozenset[str] = frozenset()
) -> _CatalogIndex:
    """One read-only pass over the catalog: every archived uuid, the newest
    payload start, and the `limit` most recently started or captured heads with their
    computed folder paths, followed by the heads for any `also` session uuids
    outside that window (W-20260929-A82: `ccw repair`'s open refusals). No
    catalog, or an unreadable one, is an empty index, never an exception and
    never a created file."""
    empty = _CatalogIndex(frozenset(), None, ())
    path = config.root / "catalog.sqlite"
    if not path.is_file() or config.archive_root is None:
        return empty
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        return empty
    try:
        rows = cast(
            list[tuple[str, str, str | None, str | None, str | None, str, int]],
            conn.execute(
                build.head_rank_cte(config)
                + "SELECT short, label, first_ts, session_uuid, captured_at, hash, hidden"
                " FROM ranked WHERE rn = 1"
            ).fetchall(),
        )
        archived: set[str] = set()
        dated: list[tuple[datetime, str, str, str | None, str | None, str | None, str, int]] = []
        newest: datetime | None = None
        for short, label, first_ts, session_uuid, captured_at, payload_hash, hidden in rows:
            # A uuid-less head (W-20261001-A56) is sampled for the desync
            # check like any other, but it has no uuid to count as archived.
            if session_uuid is not None:
                archived.add(session_uuid)
            moment = _moment(first_ts)
            if moment is None:
                continue
            if newest is None or moment > newest:
                newest = moment
            dated.append(
                (moment, short, label, first_ts, session_uuid, captured_at, payload_hash, hidden)
            )
        # A resumed old session starts long ago and is written now: the newest of the
        # two decides, so its folder is looked at too (#1674).
        dated.sort(key=lambda row: (max(row[0], _moment(row[5]) or row[0]), row[0]), reverse=True)
        sample = dated[:limit]
        in_window = {row[4] for row in sample}
        sample += [row for row in dated[limit:] if row[4] in also and row[4] not in in_window]
        sizes = _payload_sizes(conn, {row[4] for row in sample if row[4] is not None})
        uuidless = _row_sizes(conn, {row[6] for row in sample if row[4] is None})
    except sqlite3.Error:
        return empty
    finally:
        conn.close()
    recent = tuple(
        _Recent(
            build.archive_dir(
                config.archive_root,
                label,
                first_ts,
                session_uuid,
                config.archive_timezone,
                fallback_stem=build.session_stem(session_uuid, short),
            ),
            captured_at,
            payload_hash,
            short,
            archive.KnownPayload(
                session_uuid,
                first_ts,
                bool(hidden),
                sizes.get(session_uuid, {}) if session_uuid is not None else uuidless,
            ),
        )
        for _moment_, short, label, first_ts, session_uuid, captured_at, payload_hash, hidden in (
            sample
        )
    )
    return _CatalogIndex(frozenset(archived), newest, recent)


def _row_sizes(conn: sqlite3.Connection, hashes: set[str]) -> dict[str, int]:
    """sha256 -> `size_bytes` for uuid-less heads, which `_payload_sizes`
    cannot group by session. A uuid-less row is its own head, so its own size
    is the only version a folder's manifest can name."""
    if not hashes:
        return {}
    marks = ",".join("?" * len(hashes))
    rows = cast(
        list[tuple[str, int | None]],
        conn.execute(
            f"SELECT hash, size_bytes FROM session WHERE hash IN ({marks})", sorted(hashes)
        ).fetchall(),
    )
    return {payload_hash: size for payload_hash, size in rows if size is not None}


def _payload_sizes(conn: sqlite3.Connection, uuids: set[str]) -> dict[str, dict[str, int]]:
    """sha256 -> `size_bytes` for EVERY catalog version of each sampled session,
    so the quick verify finds the length of whichever payload a folder's own
    manifest names (a re-captured folder's manifest still names the older one
    until its render lands). A version with no recorded size is left out, and
    the quick verify hashes that file instead (`archive._size_matches`)."""
    if not uuids:
        return {}
    marks = ",".join("?" * len(uuids))
    rows = cast(
        list[tuple[str, str, int | None]],
        conn.execute(
            f"SELECT session_uuid, hash, size_bytes FROM session WHERE session_uuid IN ({marks})",
            sorted(uuids),
        ).fetchall(),
    )
    out: dict[str, dict[str, int]] = {}
    for session_uuid, payload_hash, size in rows:
        if size is not None:
            out.setdefault(session_uuid, {})[payload_hash] = size
    return out


def _desync_scan(
    config: Config, *, quick: bool, also: frozenset[str] = frozenset()
) -> tuple[list[_Recent], list[tuple[Path, list[archive.FolderProblem]]]]:
    """The recency sample from the catalog, verified on disk (ticket 44b).

    ORDERED BY PAYLOAD START (R12), as the folder-name walk it replaces was: an
    untouched folder still sorts by when its session happened. A sampled folder
    that is NOT on disk is verified anyway and fails with "no session JSONL in
    the folder", which is the point: it is the one place doctor checks the
    catalog against the tree.

    `quick` picks the depth of `archive.verify_folder` (W-20260929-A74):
    presence and recorded size for doctor at SessionStart, the full sha256
    check for `ccw repair`. Same sample, same rules, one scan."""
    if config.archive_root is None or not config.archive_root.is_dir():
        return [], []
    index = _catalog_index(config, _DESYNC_SAMPLE, also)
    # A bounded pool (ticket 46, W-20260929-A91): the full check reads every
    # recorded file, and 25 folders one at a time over the network share is
    # minutes. Answers come back in sample order, and a verify that raised
    # re-raises here in that order, as the serial scan did.
    checked = parallel.map_reads(
        lambda item: archive.verify_folder(
            item.folder, config.archive_timezone, known=item.known if quick else None
        ),
        index.recent,
        weigh=None if quick else (lambda item: archive.payload_bytes(item.folder)),
    )
    broken = [
        (item.folder, problems)
        for item, read in zip(index.recent, checked, strict=True)
        if (problems := read.get())
    ]
    return list(index.recent), broken


def desync_detail(
    config: Config, also: frozenset[str] = frozenset()
) -> tuple[list[Path], list[tuple[Path, list[archive.FolderProblem]]]]:
    """The most recent `_DESYNC_SAMPLE` archive folders, and which of them
    `archive.verify_folder` flags (ticket 31.5 / ticket 32). The one place the
    recency scan actually runs; `_desync` (doctor's own summary) and `ccw
    repair` (the write-side companion, cli.py `_run_repair`) both read this
    rather than re-walking the archive a second time (R9). PUBLIC, deliberately
    (unlike most of this module): it is the one thing outside doctor.py that
    legitimately needs doctor's own recency scan rather than a second copy of it.

    Since ticket 44b the sample is chosen from the CATALOG and only those
    folders are touched on disk; see `_CatalogIndex`.

    THE FULL CHECK, DELIBERATELY (W-20260929-A74): every recorded file is read
    and sha256-hashed. Doctor's own summary runs the quick check over the same
    sample, so this (the daily `ccw repair`) and the weekly `ccw archive
    --verify` are where a same-size rewrite is detected
    (tests/test_doctor_quick_desync.py::
    test_a_same_size_change_passes_doctor_but_the_full_check_catches_it).
    What repair then does with it: docs/operations.md, "What repair does with
    what it finds".

    `also` adds the folders of those session uuids even outside the sample
    (W-20260929-A82 item 6: repair's open refusals, re-checked every run until
    they verify clean); they are appended after the sample."""
    recent, broken = _desync_scan(config, quick=False, also=also)
    return [item.folder for item in recent], broken


def _history_staleness(config: Config, home: Path) -> tuple[bool, str]:
    """Whether the LIVE `~/.claude/history.jsonl` is protected by a matching
    snapshot (ticket 39c). Reads the file rather than a catalog row: this is a
    whole-machine file, not a session, so nothing in the catalog can answer for
    it.

    NEVER BLOCKING (see the `sidecars` check just below this one in `diagnose`,
    ticket 38 ruling (e), for the same posture): an unsnapshotted file is worth
    knowing about and is not a broken capture, so it must never move the exit
    code `ccw-freshness-check.py` escalates on.
    """
    path = home / ".claude" / "history.jsonl"
    try:
        data = path.read_bytes()
    except OSError:
        return True, "no history.jsonl on this machine"
    if config.archive_root is None:
        return True, "no archive configured"
    target = archive.history_snapshot_path(config.archive_root, data)
    if target.is_file():
        return True, f"snapshot up to date ({target.stem})"
    return False, f"live history.jsonl not yet snapshotted (would land at {target.name})"


def _companions_stalled(config: Config) -> tuple[bool, str]:
    """Whether the detached companions child (ticket 37 Part B) is keeping up.

    Reads logs/capture.jsonl rather than a catalog row: like `_history_staleness`
    just above, this is a MACHINE-LEVEL log, not a session, so nothing in the
    catalog can answer for it. Pairs each session's `companions-started` line
    against a `companions-done` (or a companions-originated `error`) line by
    its `session` field (the short hash, within `_COMPANIONS_WINDOW`) -- a
    start with no matching finish, older than `_COMPANIONS_GRACE_SECONDS`, is a
    child that died mid-run: the same started/ok pairing ticket 37 Part B row 1
    already proved out for `ccw-hook.log`, read here for a second log with the
    same shape.

    THE `companions: ` MESSAGE PREFIX IS WHAT MAKES THE `error` MATCH SAFE.
    `capture.jsonl` carries `error` records from several unrelated sources
    (`_log_stage_failure`, `_log_build_failure`, ...), and some of those also
    key `session` on a short hash that could coincidentally match a companions
    child's. Without the prefix, one of those could be misread as this child
    having reported in when it never ran at all. `cli._log_companions` adds the
    prefix at the one place every companions-child log line is written, so this
    reader never has to guess.

    NEVER BLOCKING (see `sidecars`/`history`/`prompts` in `diagnose`, ticket 38
    ruling (e), for the same posture): a stalled companions pass is worth
    knowing about and is not a broken capture -- the archive JSONL and catalog
    row are already durable by the time this child would even be spawned, and
    the daily sweep re-does the same work as a net. Every cannot-answer
    state (no log yet, no archive configured) reads as `ok=True` with an
    explanatory detail, never as an alarm.
    """
    if config.archive_root is None:
        return True, "no archive configured"
    path = config.root / "logs" / "capture.jsonl"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return True, "no capture.jsonl on this machine yet"
    now = datetime.now(UTC)
    cutoff = now - _COMPANIONS_WINDOW
    started: dict[str, datetime] = {}
    finished: set[str] = set()
    done_count = 0
    for line in text.splitlines():
        record = _json_object(line)
        if record is None:
            continue
        status = record.get("status")
        session = record.get("session")
        at = record.get("at")
        if not isinstance(session, str) or not isinstance(at, str):
            continue
        try:
            moment = datetime.fromisoformat(at)
        except ValueError:
            continue
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        if moment < cutoff:
            continue
        if status == "companions-started":
            started[session] = moment
        elif status == "companions-done":
            finished.add(session)
            done_count += 1
        elif status == "error" and str(record.get("message", "")).startswith("companions: "):
            finished.add(session)
    stalled = sorted(
        (
            (session, moment)
            for session, moment in started.items()
            if session not in finished
            and (now - moment).total_seconds() >= _COMPANIONS_GRACE_SECONDS
        ),
        key=lambda pair: pair[1],
    )
    if stalled:
        session, moment = stalled[0]
        return (
            False,
            f"{len(stalled)} companions pass(es) stalled, e.g. {session} started"
            f" {moment.isoformat()}",
        )
    if done_count == 0 and not started:
        return True, "no companions activity recorded in the last 7 days"
    return True, f"{done_count} companions pass(es) completed in the last 7 days"


def _dispatch_gap(
    config: Config, walk_root: Path, home: Path, sessions: Sequence[Path] | None = None
) -> tuple[bool, str]:
    """Sessions Claude Code's own SessionEnd event never told our hook about at
    all (ticket 41 Finding 4 / ticket 42 #6).

    A DIFFERENT QUESTION FROM `_overdue`, just above. `_overdue` asks "is this
    session captured yet" and gives sweep/render a generous 24h before
    flagging anything -- it cannot tell "still queued" from "the hook never
    fired" and does not try to. This asks the narrower, faster question: did
    `ccw-hook.py` ever even see this session? Its own `report()` writes a
    `started` line BEFORE anything that can die, so a session with no
    `started` line anywhere in the log means the hook never got as far as its
    first log write -- not that it crashed partway through (that failure mode
    already reaches `capture.jsonl` and `ccw status`, tickets 42 #3/#4, and is
    not this check's job to repeat).

    THAT USED TO SAY "Claude Code never invoked the hook for it at all", which
    OVERCLAIMED: `started` is written after `sys.stdin.read()`, so a hook that
    WAS dispatched and then killed while waiting on that read produced exactly
    the same silence. Ticket 43 added a `dispatched` line ahead of the read to
    tell the two apart. Until enough log history carries it, an entry here
    still cannot say which of the two happened.

    ROOT CAUSE IS OUTSIDE THIS REPO (ticket 41's addendum traces it to Claude
    Code's own hook dispatch), so this is VISIBILITY ONLY, same never-blocking
    posture as sidecars/history/prompts/companions/reconcile above (see
    `diagnose`). Ticket 41 also confirmed nothing is actually AT RISK from this
    mechanism alone -- `ccw sweep`'s daily scan does not depend on the hook
    ever having fired, so every session behind a dispatch gap still gets
    captured. The value here is a SessionStart-speed signal that the gap is
    happening again, instead of a peer session noticing days into an incident.

    BOUNDED TWICE. Only sessions NOT YET ARCHIVED pay for a payload read at all
    (an archived session's hook, having plainly worked or been overtaken by
    sweep, is not in question). And only ones whose last activity falls inside
    `_DISPATCH_WINDOW` are counted -- a much older, already-known gap is `ccw
    reconcile`'s job to remember, not this SessionStart-cheap line's.
    """
    log_path = home / ".claude" / "logs" / "ccw-hook.log"
    try:
        text = log_path.read_text(encoding="utf-8")
    except OSError:
        return True, "no ccw-hook.log on this machine yet"

    now = datetime.now(UTC)
    cutoff = now - _DISPATCH_WINDOW
    started: set[str] = set()
    for line in text.splitlines():
        record = _json_object(line)
        if record is None:
            continue
        if record.get("status") != "started":
            continue
        session = record.get("session")
        ts = record.get("ts")
        if not isinstance(session, str) or not isinstance(ts, str):
            continue
        moment = _moment(ts)
        if moment is not None and moment < cutoff:
            continue
        started.add(session)

    # Ticket 44b: the archived set is the catalog's, not a tree walk.
    archived = _catalog_index(config, 0).archived

    if sessions is None:
        sessions = sweep.source_transcripts(walk_root)[0]
    grace_cutoff = now - timedelta(seconds=_DISPATCH_GRACE_SECONDS)
    gaps: list[tuple[Path, datetime]] = []
    for path in sessions:
        uuid = path.name.removesuffix(".jsonl")
        if uuid in archived or uuid in started:
            continue
        moment = _moment(_last_activity(path))
        if moment is None or moment >= grace_cutoff or moment < cutoff:
            continue
        gaps.append((path, moment))

    # The hash is the identity: a file not named by its session's id can be cataloged
    # (#1688), as `_overdue` already asks.
    missing = set(_uncataloged(config, [path for path, _when in gaps]))
    gaps = [pair for pair in gaps if pair[0] in missing]
    if not gaps:
        return True, "0 session(s) missing a hook dispatch"
    gaps.sort(key=lambda pair: pair[1])
    first, moment = gaps[0]
    return (
        False,
        f"{len(gaps)} session(s) never reached ccw-hook.log, e.g. {first.stem}"
        f" last active {moment.isoformat()}",
    )


def _stray_tmps(config: Config, session_uuid: str, transcript: Path) -> list[Path]:
    """The half-written temp files `store`'s writer leaves in one dead hook run's
    archive folder, found without walking the archive: the label comes from the
    catalog (the session's row, or else the project capture registered for its
    cwd before it wrote anything), then ONE label listing finds the folder.
    Read-only and never raises: any doubt is "none found" (W-20260929-A105)."""
    if config.archive_root is None:
        return []
    path = config.root / "catalog.sqlite"
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            row = cast(
                "tuple[object, ...] | None",
                conn.execute(
                    "SELECT p.label FROM session s JOIN project p ON p.id = s.project_id"
                    " WHERE s.session_uuid = ? LIMIT 1",
                    (session_uuid,),
                ).fetchone(),
            )
            if row is None:
                cwd = parser.parse_session(transcript.read_bytes()).cwd
                project = (
                    registry.project_for_path(conn, cwd, "cwd")
                    if cwd
                    else registry.project_for_path(conn, transcript.parent.name, "encoded_dir")
                )
                if project is not None:
                    row = cast(
                        "tuple[object, ...] | None",
                        conn.execute(
                            "SELECT label FROM project WHERE id = ?", (project,)
                        ).fetchone(),
                    )
        finally:
            conn.close()
        if row is None:
            return []
        folder = archive.session_folder(
            config.archive_root, str(row[0]), session_uuid, config.archive_timezone
        )
        return sorted(folder.glob(".*.tmp")) if folder is not None else []
    except (OSError, sqlite3.Error, ValueError):
        return []


# A completed `ccw sweep` writes this run summary to capture.jsonl as it ends
# (cli._log_run_summary); a refusal writes "sweep: refused: ...", which is not one.
_SWEEP_DONE = re.compile(r"^sweep: \d+ items")


def _last_sweep_completed(config: Config) -> datetime | None:
    """When the most recent `ccw sweep` finished, from its run summary in
    capture.jsonl, or None when no completed sweep is recorded. Read-only."""
    try:
        text = (config.root / "logs" / "capture.jsonl").read_text(encoding="utf-8")
    except OSError:
        return None
    latest: datetime | None = None
    for line in text.splitlines():
        if '"sweep: ' not in line:
            continue
        record = _json_object(line)
        if record is None:
            continue
        message, at = record.get("message"), record.get("at")
        if not isinstance(message, str) or not _SWEEP_DONE.match(message):
            continue
        moment = _moment(at if isinstance(at, str) else None)
        if moment is not None and (latest is None or moment > latest):
            latest = moment
    return latest


# W-20260930-A28: `cli._log_sweep_started` writes this just before `sweep.sweep`
# takes its lock, so a start younger than this is not judged yet.
_SWEEP_START_GRACE_SECONDS = 120
_RUN_FAILURES = re.compile(r"\b[1-9]\d* (?:failed|still broken)\b")
_START_PID = re.compile(r"^(?:sweep|repair|archive) started \(pid (\d+)\)$")


def _pid_alive(pid: int) -> bool:
    """Conservative, like `store`'s own lock-holder probe: anything short of a
    definite ESRCH counts as alive, so a doubtful answer never reports a death."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _sweep_unfinished(config: Config) -> tuple[bool, str]:
    """A `ccw sweep` that wrote its start line and never its run summary (W-20260930-A28).

    Pairs lines in FILE order (the log is append-only): a `sweep-started` record
    opens an invocation and a later `sweep: ` run summary closes it, whether a
    completed run, a failed one or a lock refusal (which closes only its own). An open
    start older than
    `_SWEEP_START_GRACE_SECONDS` is dead only when its recorded pid is gone AND no
    process holds the sweep lock. The pid is the main witness because `sweep.sweep`
    releases its lock before `cli._run_sweep` runs the sweep-triggered build and the
    coverage scan, so a live sweep on the share spends a long tail with no sweep lock.

    NEVER BLOCKING, the `companions` posture (ticket 38 ruling (e)): the next sweep
    redoes the work, and `overdue` already fails when sessions stay uncaptured. This
    line says WHY beside it. Every cannot-answer state reads as ok."""
    return _job_unfinished(
        config, "sweep", lambda record, message: message.startswith("sweep: "), "sweep"
    )


def _job_unfinished(
    config: Config,
    verb: str,
    closes: Callable[[dict[str, object], str], bool],
    lock: str | None,
) -> tuple[bool, str]:
    """A scheduled job's run that wrote its `<verb>-started` line and never the
    record that closes it (W-20260930-A28 for sweep; repair and archive since
    the review of 71d5aec, 2026-10-10). `closes(record, message)` says which
    record ends a run: any run summary, a refusal or a crash. Same pairing,
    grace, pid and lock witnesses and never-blocking posture for every job."""
    read = _job_starts(config.root, verb, closes)
    if read is None:
        return True, "no capture.jsonl on this machine yet"
    open_start, last_start, ending = read
    if last_start is None:
        return True, f"no {verb} start recorded yet"
    if open_start is None:
        detail = f"last {verb} started {last_start.isoformat()} and finished"
        # #1691: a sweep that ended with 767 failures read as a plain "finished".
        if (failed := _RUN_FAILURES.search(ending)) is not None:
            return False, f"{detail} with {failed.group(0)}: see logs/capture.jsonl"
        return True, detail
    moment, pid = open_start
    if (datetime.now(UTC) - moment).total_seconds() < _SWEEP_START_GRACE_SECONDS:
        return True, f"a {verb} started {moment.isoformat()}, moments ago"
    held = lock is not None and store.lock_is_held(config.root, lock)
    if (pid is not None and _pid_alive(pid)) or held:
        return True, f"a {verb} is running, started {moment.isoformat()}"
    lock_note = f", {lock} lock free" if lock is not None else ""
    return (
        False,
        f"the last {verb} started {moment.isoformat()} and never finished (no run summary,"
        f" process gone{lock_note}: killed or crashed); the next ccw {verb} redoes"
        " its work",
    )


def _job_starts(
    root: Path, verb: str, closes: Callable[[dict[str, object], str], bool]
) -> tuple[tuple[datetime, int | None] | None, datetime | None, str] | None:
    """capture.jsonl read for one job: (its open start and recorded pid, or None
    when every start has its closing record; the start of its latest run, or None
    when none was ever recorded; how the latest run that did its work ended).
    None when capture.jsonl cannot be read.

    A REFUSAL ENDS ONLY ITS OWN START, the newest one (#1706). Closing every start
    hid a killed run behind the refused run that came after it. A run that did its
    work closes them all: it redid what a killed one before it left.
    """
    try:
        text = (root / "logs" / "capture.jsonl").read_text(encoding="utf-8")
    except OSError:
        return None
    open_starts: list[tuple[datetime, int | None]] = []
    last_start: datetime | None = None
    ran: tuple[datetime, str] | None = None
    for line in text.splitlines():
        if f'"{verb}' not in line:
            continue
        record = _json_object(line)
        if record is None:
            continue
        message = record.get("message")
        if not isinstance(message, str):
            continue
        if record.get("status") == f"{verb}-started":
            at = record.get("at")
            moment = _moment(at if isinstance(at, str) else None)
            if moment is None:
                continue
            pid = _START_PID.match(message)
            open_starts.append((moment, int(pid.group(1)) if pid else None))
            last_start = moment
        elif closes(record, message):
            newest = open_starts.pop() if open_starts else None
            if message.startswith(f"{verb}: refused: "):
                continue
            open_starts.clear()
            if newest is not None:
                ran = (newest[0], message)
    if ran is not None:
        last_start = ran[0]
    return open_starts[-1] if open_starts else None, last_start, ran[1] if ran else ""


def _hook_unfinished(config: Config, home: Path) -> tuple[bool, str, bool]:
    """SessionEnd hook runs that wrote `started` and never finished (W-20260929-A105).

    Returns (ok, detail, blocking). `ccw-hook.py` writes `started` before it runs
    `ccw hook` and an `ok`, `error` or `capture-error` line after (since
    W-20261001-A65 that line comes from its detached runner, a second process,
    which is why runs pair by session id); a `started` with
    nothing after it, older than the hook's own timeout plus a margin, is a run
    that was killed. Read over the same bounded window as the dispatch check.

    TWO SEVERITIES (Gavin, 2026-09-29, option 1). A dead run whose session has no
    catalog row is a WARNING at once: the next `ccw sweep` re-captures it from
    `~/.claude`. It turns BLOCKING only when a sweep has COMPLETED after the run
    started (its run summary in capture.jsonl) and the session still has no row,
    because then the net meant to catch it has missed. A run since captured is
    clean. Stray `.tmp` files in those runs' folders are named and left in place
    (tests/test_doctor_dead_hook.py::
    test_a_dead_hook_with_no_sweep_since_is_a_warning_that_names_the_tmp).

    A hook killed before it wrote `started` leaves nothing here to find.
    """
    log_path = home / ".claude" / "logs" / "ccw-hook.log"
    try:
        text = log_path.read_text(encoding="utf-8")
    except OSError:
        return True, "no ccw-hook.log on this machine yet", False
    now = datetime.now(UTC)
    cutoff = now - _DISPATCH_WINDOW
    pending: dict[str, tuple[datetime, str]] = {}
    for line in text.splitlines():
        record = _json_object(line)
        if record is None:
            continue
        if record.get("source", "ccw-hook") != "ccw-hook":
            continue
        state, session = record.get("status"), record.get("session")
        stamp = record.get("ts")
        moment = _moment(stamp if isinstance(stamp, str) else None)
        if not isinstance(session, str) or moment is None or moment < cutoff:
            continue
        if state == "started":
            pending[session] = (moment, str(record.get("detail", "")))
        elif state != "dispatched":
            pending.pop(session, None)
    dead = sorted(
        (
            (session, moment, detail)
            for session, (moment, detail) in pending.items()
            if (now - moment).total_seconds() >= _HOOK_GRACE_SECONDS
        ),
        key=lambda item: item[1],
    )
    if not dead:
        return True, "0 hook run(s) started and never finished in the last 7 days", False
    cataloged = status.cataloged_session_uuids(config.root)
    lost = [item for item in dead if item[0] not in cataloged]
    strays = [
        tmp
        for session, _moment, detail in dead
        for tmp in _stray_tmps(config, session, Path(detail))
    ]
    tmp_note = (
        f"; {len(strays)} stray .tmp file(s) left in place, e.g. {strays[0]}"
        if strays
        else ""
    )
    if not lost:
        return (
            True,
            f"{len(dead)} hook run(s) never finished in the last 7 days, all since"
            f" captured{tmp_note}",
            False,
        )
    swept = _last_sweep_completed(config)
    missed = [item for item in lost if swept is not None and swept > item[1]]
    if missed:
        session, moment, _detail = missed[0]
        return (
            False,
            f"{len(missed)} hook run(s) started and never finished and a ccw sweep"
            f" completed since ({swept.isoformat() if swept else ''}) without capturing"
            f" them, e.g. {session} started {moment.isoformat()}{tmp_note}",
            True,
        )
    session, moment, _detail = lost[0]
    return (
        False,
        f"{len(lost)} hook run(s) started and never finished, no catalog row yet,"
        f" e.g. {session} started {moment.isoformat()}; the next ccw sweep"
        f" re-captures from ~/.claude{tmp_note}",
        False,
    )


def pending_under_lock(folder: Path, problem: archive.FolderProblem, since: float) -> bool:
    """`_written_after_manifest` with the batch's start, public for `ccw repair`
    (W-20260929-A82, F1): the one batch-lock pending rule doctor and repair both
    apply (R9)."""
    return _written_after_manifest(folder, problem, since)


def batch_started_at(root: Path) -> float | None:
    """When the EARLIEST currently held batch lock was taken, or None when no
    batch is running. A pure read (`store.lock_acquired_at`, fix-os-locks, over
    `store.lock_is_held`), so doctor stays read-only by construction; `build.build()`
    holds its lock for its whole per-head loop, so this cannot expire mid-batch
    the way a fixed timer would (ticket 34).

    W-20260929-A82 item 2: the START matters, not just "held". A file written before that moment
    was not written by any running batch, so the lock never excuses it: a
    15:30 repair inside a 12:30 sweep's lock must still refuse damage made at
    11:00 (tests/test_repair_sendback.py::
    test_damage_older_than_the_lock_is_refused_on_day_one).

    #8524 (2026-11-28): a sweep is ONE batch under TWO locks. `sweep.sweep`
    releases locks/sweep before `cli._run_sweep` runs the sweep-triggered build
    under locks/build, so for the build's whole tail the held lock's start was
    hours after the files the sweep itself wrote (prompts.jsonl, payloads), and
    doctor FAILed on folders that were only queued. So while any batch lock is
    held, an open `sweep-started` record (no run summary after it) whose
    recorded pid is alive moves the start back to the sweep's own start. No
    lock held means no batch, whatever capture.jsonl says, and a dead sweep's
    start never excuses anything
    (tests/test_repair_sendback.py::test_a_dead_sweeps_start_never_excuses_a_file)."""
    starts = [
        taken
        for name in _BATCH_LOCK_NAMES
        if (taken := store.lock_acquired_at(root, name)) is not None
    ]
    if not starts:
        return None
    read = _job_starts(root, "sweep", lambda _record, message: message.startswith("sweep: "))
    if read is not None and read[0] is not None:
        moment, pid = read[0]
        if pid is not None and _pid_alive(pid):
            starts.append(moment.timestamp())
    return min(starts)


def _written_after_manifest(
    folder: Path, problem: archive.FolderProblem, since: float | None = None
) -> bool:
    """True when `problem` names a file written after the folder's manifest was
    last written (2026-09-29): `ccw sweep` replaces a payload with a larger one,
    splits `prompts.jsonl`, grows a sub-agent or copies a renamed title in its
    first pass, and only its own later `build.build()` rewrites the manifest to
    match. Only consulted while a batch lock is held, by doctor and, since
    W-20260929-A82 (ruling: Gavin, F1), by `ccw repair`. A file OLDER than its
    manifest is never excused: the running batch did not write it.

    The file is the one `archive.verify_folder` names on the problem
    (`FolderProblem.path`), never re-derived from the message text. Every
    file-level mismatch carries one, so the rule covers every shape; a missing
    file carries none and is judged by the `missing ` rule instead.

    `since` (the batch's start, `batch_started_at`) narrows it for the lock
    case (W-20260929-A82 item 2): the file must ALSO be written at or after the
    lock was taken, or the running batch did not write it. The lock file lives
    on this machine's disk and the archive may sit on a share whose server sets
    file times, so a clock gap between the two shifts the boundary by that gap
    (ASSUMED seconds; a batch runs for hours)."""
    target = problem.path
    if target is None:
        return False
    # R1 as amended: `verify_folder` already decided these bytes differ (by
    # sha256 on the full check, by a length that proves it on doctor's quick
    # check); mtime only orders "which was written later" for alarm timing.
    try:
        written = target.stat().st_mtime
        after_manifest = written > (folder / "manifest.json").stat().st_mtime
    except OSError:
        return False
    return after_manifest and (since is None or written >= since)


def _recaptured_after_manifest(
    folder: Path, problem: archive.FolderProblem, payload_hash: str | None
) -> bool:
    """A payload mismatch that is a re-capture still rendering (W-20260929-A62):
    the JSONL is newer than the manifest (`_written_after_manifest`) AND hashes
    to the catalog's current head. A re-capture writes the JSONL and then its
    catalog row, so the two agree; a file altered by anything else matches no
    row. R1: that equality is decided by sha256, never by size.

    Only the payload shape. With no lock held nothing in ccw writes
    `prompts.jsonl` (its one writer is sweep, under the sweep lock), so a newer
    one here was written by something else and is never excused
    (tests/test_doctor.py::
    test_a_newer_prompts_file_with_no_lock_fails_even_inside_the_grace)."""
    if problem.problem != _PAYLOAD_MISMATCH:
        return False
    if not _written_after_manifest(folder, problem):
        return False
    return _payload_is_head(folder, payload_hash)


_PAYLOAD_MISMATCH = "JSONL does not match manifest source_hash"


def _payload_is_head(folder: Path, head_hash: str | None) -> bool:
    """The folder's JSONL hashes to the catalog's current head: the bytes are the
    ones ccw captured last (a re-capture writes the JSONL, then its row). R1: by
    sha256, never by size. The one rule `_recaptured_after_manifest` (doctor's
    pending) and `unexplained` (repair's refusal) both read (R9)."""
    target = archive.sole_jsonl(folder)
    if target is None or head_hash is None:
        return False
    try:
        return store.sha256_hex(target.read_bytes()) == head_hash
    except OSError:
        return False


# ccw's own `write_if_changed` files (W-20260929-A82 item 4): ccw legitimately
# rewrites both (an extraction fix, a rename during a resume), so a mismatch on
# either is one ccw can explain, and the writers adopt it (the stated F3 limit).
_REWRITABLE = (archive.PROMPTS_FILE, archive.CUSTOM_TITLE_FILE)
_MISSING_MANIFEST = "missing manifest.json"


def unexplained(
    folder: Path,
    problems: Sequence[archive.FolderProblem],
    head_hash: str | None,
    *,
    copies_match_sources: bool,
) -> list[archive.FolderProblem]:
    """The problems ccw itself cannot explain, so `ccw repair` must not re-render
    over them (W-20260929-A82; ruling: Gavin, 2026-09-29).

    EXPLAINED, closed list:
    - a missing generated PAGE (`missing `, the detached render child died,
      ticket 32);
    - a missing `manifest.json`, ONLY when `copies_match_sources` (every copied
      companion file and sub-agent in the folder equals a source file in
      ~/.claude byte for byte; `archive.copies_match_sources`). With no manifest
      there is no record to keep, so a render would record whatever is on disk:
      that back door stays shut unless the sources vouch for every file (item 3);
    - a payload mismatch whose JSONL hashes to the catalog head (a re-capture);
    - a sub-agent that GREW (`FolderProblem.grew`, a live resume; F3, A76);
    - a `prompts.jsonl` or `custom-title.json` mismatch (`_REWRITABLE`, item 4).
    Everything else is unexplained: a sub-agent that changed without growing, a
    companion file that changed or vanished, a payload that matches no head, an
    unreadable manifest, a wrong name. A re-render rewrites the manifest from the
    files on disk, so rendering over any of these would erase the only evidence
    (tests/test_repair_refuses_unexplained.py, tests/test_repair_sendback.py)."""
    return [p for p in problems if not _explained(folder, p, head_hash, copies_match_sources)]


def _explained(
    folder: Path, p: archive.FolderProblem, head_hash: str | None, copies_match_sources: bool
) -> bool:
    if p.problem == _MISSING_MANIFEST:
        return copies_match_sources
    if p.problem.startswith("missing ") or p.grew:
        return True
    if p.path is not None and p.path.name in _REWRITABLE and p.path.parent == folder:
        return True
    return p.problem == _PAYLOAD_MISMATCH and _payload_is_head(folder, head_hash)


# The capture.jsonl statuses that mark the hook's pipeline moving for one
# session (W-20260929-A62): the hook's own `ok` line with message "captured"
# (`cli._report_capture`), then the companions child's pair (`cli._log_companions`).
# `render-done` (`cli._log_render_done`) is the end. Keyed by the `session` short.
_PIPELINE_PROGRESS = frozenset({"companions-started", "companions-done"})
_PIPELINE_DONE = "render-done"


def _pipeline_in_flight(config: Config, shorts: set[str], now: datetime) -> dict[str, bool]:
    """For each short that has pipeline lines in logs/capture.jsonl: whether its
    render is still coming. True while the LATEST of its lines (file order, the
    log is append-only) is a progress line under `_COMPANIONS_GRACE_SECONDS` old;
    False once `render-done` is the latest line, or the pipeline has been silent
    past that ceiling (a dead helper). A short with no lines is absent, and the
    caller falls back to the `captured_at` grace.

    The ceiling runs from the latest progress line, so the copy gets the same
    300 s the companions stall check allows it, and the render gets 300 s from
    the copy's end. Log times are compared only with `now`, never with file
    mtimes: the share's clock and this machine's can differ.

    SessionStart cost: called only when a sampled folder is awaiting a render
    with no batch lock held, so a healthy run never reads the log here. When it
    does, lines are prefiltered by substring before JSON parsing and only the
    last `_COMPANIONS_WINDOW` counts, the same window `_companions_stalled` uses."""
    if not shorts:
        return {}
    try:
        text = (config.root / "logs" / "capture.jsonl").read_text(encoding="utf-8")
    except OSError:
        return {}
    cutoff = now - _COMPANIONS_WINDOW
    latest: dict[str, tuple[bool, datetime]] = {}
    for line in text.splitlines():
        if not any(short in line for short in shorts):
            continue
        record = _json_object(line)
        if record is None:
            continue
        session = record.get("session")
        status_value = record.get("status")
        if not isinstance(session, str) or session not in shorts:
            continue
        if status_value == _PIPELINE_DONE:
            progress = False
        elif status_value in _PIPELINE_PROGRESS or (
            status_value == "ok" and record.get("message") == "captured"
        ):
            progress = True
        else:
            continue
        at = record.get("at")
        moment = _moment(at) if isinstance(at, str) else None
        if moment is None or moment < cutoff:
            continue
        latest[session] = (progress, moment)
    ceiling = timedelta(seconds=_COMPANIONS_GRACE_SECONDS)
    return {
        short: progress and (now - moment) <= ceiling
        for short, (progress, moment) in latest.items()
    }


def _desync(config: Config) -> tuple[int, int, int, str | None]:  # pyright: ignore[reportUnusedFunction]
    """`_desync_full` without its repair hint: the four values the desync tests
    unpack (over 30 call sites in tests/), kept so they need no change."""
    checked, problems, pending, first, _render_only = _desync_full(config)
    return checked, problems, pending, first


def _desync_full(config: Config) -> tuple[int, int, int, str | None, bool]:
    """Verify the most recently captured archive folders against their own manifests
    (ticket 31.5). Returns (checked, problems, pending, first problem description or
    None) -- `problems` is what blocks `report.ok`; `pending` never does.

    BOUNDED, DELIBERATELY (see `_DESYNC_SAMPLE`): a full pass over a 21,000+
    folder tree is not SessionStart-cheap -- that cost is exactly what ticket 31
    exists to remove elsewhere.

    QUICK, DELIBERATELY (W-20260929-A74; ruling: Gavin, 2026-09-29, option 1):
    each sampled folder gets `archive.verify_folder`'s quick depth, presence and
    recorded size by `stat`, with no sha256 and no JSONL parse. The full check
    over the same 25 folders read 118 MB in 557 opens over the network share and
    took 17 to 44 s against the freshness hook's 45 s. A re-capture still shows:
    its new JSONL is longer than the payload the stale manifest names, so the
    mismatch appears and the pending rules below judge it exactly as before,
    hashing that ONE file only then. A same-size rewrite does not show here;
    `desync_detail` (daily `ccw repair`) and the weekly verify catch it.

    PENDING VS. PROBLEM (ticket 34). A folder missing its generated files is not
    always broken: `ccw sweep` can capture hundreds of sessions in under two
    minutes and then render them afterward through `build.build()`, which takes
    real wall-clock time (measured 2026-09-01: one ordinary session took 7m14s
    from capture to fully rendered, inside a 446-session batch). Sampling mid-batch
    used to report every still-queued folder as broken -- confirmed as the real
    mechanism behind a live false alarm the same day (`ccw-watch`'s RED banner
    fired 24 seconds after one such folder was captured).

    NARROW ON PURPOSE: a folder reclassifies as PENDING only when EVERY one of
    its problems is a missing-generated-file problem (`FolderProblem.problem`
    starting with "missing ", the one shape `archive.verify_folder` produces for
    a not-yet-rendered file -- see `GENERATED_NAMES`) AND either a sweep/build
    batch is currently running (`batch_started_at`, covering the bulk
    case for as long as it actually takes) or the folder was captured within
    `_PENDING_GRACE_SECONDS` of now (covering the live hook's own single-session
    detached render child, which holds no lock at all). Any OTHER problem shape
    on a folder -- a hash mismatch, an unreadable manifest, a missing/altered
    sub-agent, a name that disagrees with its own payload -- always counts as a
    real problem regardless of timing, because none of those describe "still
    queued"; they describe something actually wrong. A folder with a mix (some
    missing files AND, say, a hash mismatch) is real too, for the same reason.
    Pending folders are still counted and still surfaced in the detail text -- a
    genuinely stuck pending item does not become invisible, it just does not
    trip the alarm on its own.

    WIDENED 2026-09-29, for one more "still queued" shape and only under a live
    batch lock: a payload or `prompts.jsonl` mismatch whose file is NEWER than
    the folder's manifest (`_written_after_manifest`). A hand-run sweep on the
    network share held its lock for over an hour between writing those files
    and re-rendering the manifests, and doctor FAILed five session-starts in a
    row on folders that were only waiting. The cost, accepted: a file altered
    by something else DURING a batch reads as pending until the lock is
    released, then fails.

    WIDENED AGAIN 2026-09-29 (W-20260929-A62; ruling: Gavin, option 2, "hash
    check plus the clock starts when the save finishes"), for the hook's own
    pipeline with NO lock held. Since 78daa4f the hook's render waits for the
    companions copy, so a re-capture's new JSONL sits newer than the old manifest
    for the copy-plus-render time. A folder whose every problem is a missing
    file or a re-captured payload (`_recaptured_after_manifest`: newer than the
    manifest AND hashing to the catalog's current head) reads as pending while
    its pipeline is still moving (`_pipeline_in_flight`: no `render-done` yet,
    last progress line under `_COMPANIONS_GRACE_SECONDS` old). With no pipeline
    lines at all for the session, the `captured_at` grace above still decides.
    The hash clause is what keeps a freshly captured folder whose JSONL was
    altered red (tests/test_doctor.py::
    test_a_tampered_folder_is_never_pending_even_inside_the_grace_window,
    test_a_tampered_recapture_inside_the_pipeline_window_fails); a mismatch that
    outlives its own `render-done`, or a pipeline silent past the ceiling, is a
    problem (test_a_mismatch_after_render_done_fails_at_once,
    test_a_recapture_past_the_ceiling_with_no_render_done_fails).
    """
    recent, broken = _desync_scan(config, quick=True)
    folders = [item.folder for item in recent]
    if not broken:
        return len(folders), 0, 0, None, False
    # broken is non-empty only when the scan actually verified a configured
    # archive, so config.root is a real warehouse to check locks against.
    batch_since = batch_started_at(config.root)
    batch_active = batch_since is not None
    now = datetime.now(UTC)
    problems: list[tuple[Path, list[archive.FolderProblem]]] = []
    pending_count = 0
    captured = {item.folder: item.captured_at for item in recent}
    hashes = {item.folder: item.payload_hash for item in recent}
    shorts = {item.folder: item.short for item in recent}
    awaiting: dict[Path, bool] = {
        folder: all(
            p.problem.startswith("missing ")
            or _recaptured_after_manifest(folder, p, hashes.get(folder))
            for p in folder_problems
        )
        for folder, folder_problems in broken
    }
    in_flight = (
        {}
        if batch_active
        else _pipeline_in_flight(
            config,
            {s for f, s in shorts.items() if s is not None and awaiting.get(f)},
            now,
        )
    )
    for folder, folder_problems in broken:
        batch_queued = batch_active and all(
            p.problem.startswith("missing ") or _written_after_manifest(folder, p, batch_since)
            for p in folder_problems
        )
        recapture_queued = awaiting[folder]
        # TICKET 44c: the grace is measured from CAPTURE time (the catalog's
        # wall-clock `captured_at`), not from the session's own start time in
        # the folder name. A 2020 session swept a minute ago is exactly the
        # shape of a render child still running on a slow disk, and the old
        # anchor called it broken on sight. The folder-name moment is only the
        # fallback for a folder the catalog does not carry a stamp for.
        moment = _moment(captured.get(folder)) or _folder_moment(folder.name)
        within_grace = moment is not None and (now - moment) <= timedelta(
            seconds=_PENDING_GRACE_SECONDS
        )
        short = shorts.get(folder)
        pipeline = in_flight.get(short) if short is not None else None
        still_coming = within_grace if pipeline is None else pipeline
        if batch_queued or (recapture_queued and still_coming):
            # Counted the same unit as `problem_count` below (individual
            # FolderProblem entries, e.g. up to one per GENERATED_NAMES file),
            # not folders -- so "N problem(s)" and "M pending render(s)" stay
            # directly comparable in the detail text.
            pending_count += len(folder_problems)
        else:
            problems.append((folder, folder_problems))
    problem_count = sum(len(p) for _, p in problems)
    first = f"{problems[0][0].name}: {problems[0][1][0].problem}" if problems else None
    # W-20260929-A191 (#1659): when every real problem is a missing generated
    # file (a killed sweep or render), re-rendering is the whole fix, so the
    # FAIL line can name `ccw repair`. Any other shape keeps today's wording.
    render_only = bool(problems) and all(
        p.problem.startswith("missing ") for _, folder_problems in problems for p in folder_problems
    )
    return len(folders), problem_count, pending_count, first, render_only


def _overdue(
    config: Config, walk_root: Path, sessions: Sequence[Path] | None = None
) -> tuple[int, str | None]:
    """Uncaptured sessions that the rest of the corpus has moved on without.

    RELATIVE TO THE CORPUS, not to the wall clock, and that is a deliberate
    choice rather than a convenience. A session still being written is not
    missed, so "older than N hours" would flag the session doctor is being run
    from. Comparing against the NEWEST activity anywhere in the source tree asks
    the question that actually matters: have other sessions ended since this one
    while it stayed uncaptured? It is also deterministic, so it can be tested
    without freezing a clock.
    """
    if config.archive_root is None:
        return 0, None
    # Ticket 44b: both the archived set and the newest payload start come from
    # the catalog (`_CatalogIndex`), which is the same R12 anchor the folder
    # names carried, without listing 31k folders at every SessionStart.
    index = _catalog_index(config, 0)
    archived = index.archived
    newest_archived = index.newest_start
    # ONLY THE UNCAPTURED ARE READ. The first version parsed every transcript in
    # the source tree to find the newest activity: 35 SECONDS on a 14,000-session
    # corpus. A health check nobody wants to wait for does not get run, which is
    # the crying-wolf failure wearing different clothes.
    #
    # THE ANCHOR STAYS IN PAYLOAD TIME. An earlier attempt used the catalog's
    # last capture, which is WALL-CLOCK, and comparing it to session timestamps
    # made January fixtures look overdue on an August machine. Archive folder
    # names carry the session's own start time in the pinned zone, so the newest
    # of them is a payload-derived anchor that costs a directory listing (R12).
    if sessions is None:
        sessions = sweep.source_transcripts(walk_root)[0]
    stamps: dict[Path, datetime] = {}
    for path in sessions:
        if path.name.removesuffix(".jsonl") in archived:
            continue
        moment = _moment(_last_activity(path))
        if moment is not None:
            stamps[path] = moment
    # THE NAME IS A SHORTCUT, THE HASH IS THE IDENTITY (R1, F4). A file whose
    # stem is not a cataloged uuid can still be captured: a `claude -p`
    # stream-json output saved as `armC.jsonl` carries no `sessionId`, is
    # cataloged by its hash with `session_uuid` NULL, and was read here as
    # overdue forever (W-20261001-A56: the one blocking FAIL behind that day's
    # freshness alert).
    #
    # ONLY A HASH THAT CAN CHANGE THE ANSWER IS TAKEN (engage #12800): the
    # newest files, until one is not cataloged or none can move the anchor, and
    # the files the anchor then calls overdue.
    anchor = newest_archived
    for path, last in sorted(stamps.items(), key=lambda item: item[1], reverse=True):
        if anchor is not None and last <= anchor:
            break
        if _uncataloged(config, [path]):
            anchor = last
            break
    if anchor is None:
        return 0, None
    cutoff = anchor - timedelta(seconds=_OVERDUE_SECONDS)
    overdue = _uncataloged(config, [path for path, last in stamps.items() if last < cutoff])
    oldest = min((stamps[p] for p in overdue), default=None)
    return len(overdue), (oldest.isoformat() if oldest else None)


def _uncataloged(config: Config, paths: Sequence[Path]) -> list[Path]:
    """The `paths` whose content the catalog does not hold. A file that cannot
    be read is left out: there is nothing to judge."""
    hashes: dict[Path, str] = {}
    for path in paths:
        try:
            hashes[path] = store.sha256_file(path)
        except OSError:
            continue
    cataloged = _cataloged_hashes(config, set(hashes.values()))
    return [path for path, digest in hashes.items() if digest not in cataloged]


def _unreadable(config: Config) -> tuple[int, int, int, str | None]:
    """(checked, visible missing, hidden missing, first example) over every
    uuid-less catalog head: is its JSONL where every reader looks for it?

    WHY ONLY THE UUID-LESS. They are the population whose folder name came
    from a fallback stem, and the writers and readers spelled that stem two
    ways until W-20261001-A56, so a head can be cataloged and archived and
    still unreadable. Uuid-bearing heads are covered by the desync sample;
    checking all ~31k on a network share at SessionStart is the cost ticket 44
    removed. One stat per uuid-less head (23 on this machine, 2026-10-01).

    The example names a legacy `<stamp>_session/` folder when one sits where
    the pre-fix hook wrote it, because that is the fix: a rename, not a
    re-capture.
    """
    path = config.root / "catalog.sqlite"
    if config.archive_root is None or not path.is_file():
        return 0, 0, 0, None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        return 0, 0, 0, None
    try:
        rows = cast(
            list[tuple[str, str, str | None, int]],
            conn.execute(
                build.head_rank_cte(config)
                + "SELECT short, label, first_ts, hidden FROM ranked"
                " WHERE rn = 1 AND session_uuid IS NULL"
            ).fetchall(),
        )
    except sqlite3.Error:
        return 0, 0, 0, None
    finally:
        conn.close()
    visible = hidden = 0
    example: str | None = None
    for short, label, first_ts, is_hidden in rows:
        stem = build.session_stem(None, short)
        folder = build.archive_dir(
            config.archive_root, label, first_ts, None, config.archive_timezone,
            fallback_stem=stem,
        )
        if (folder / f"{stem}.jsonl").is_file():
            continue
        if is_hidden:
            hidden += 1
            continue
        visible += 1
        if example is None:
            # The bare stem the pre-fix writers used, named here only to find
            # what they left behind.
            legacy = folder.with_name(
                build.archive_folder_name(
                    first_ts, None, config.archive_timezone, fallback_stem="session"
                )
            )
            where = f"{folder.parent.name}/{folder.name}"
            if (legacy / "session.jsonl").is_file():
                where += (
                    f": legacy {legacy.name}/ beside it, rename with"
                    " tools/rename_uuidless_folders.py"
                )
            example = where
    return len(rows), visible, hidden, example


def _cataloged_hashes(config: Config, hashes: set[str]) -> frozenset[str]:
    """Which of `hashes` the catalog holds, read-only. No catalog, or an
    unreadable one, answers none, so nothing is cleared that is not proven."""
    path = config.root / "catalog.sqlite"
    if not hashes or not path.is_file():
        return frozenset()
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        return frozenset()
    try:
        marks = ",".join("?" * len(hashes))
        rows = cast(
            list[tuple[str]],
            conn.execute(
                f"SELECT hash FROM session WHERE hash IN ({marks})", sorted(hashes)
            ).fetchall(),
        )
    except sqlite3.Error:
        return frozenset()
    finally:
        conn.close()
    return frozenset(row[0] for row in rows)


def _archive_root_check(config: Config) -> tuple[bool, str]:
    """Is `archive_root` the tree it was configured as (ticket 44a)?

    BLOCKING, unlike the informational lines around it, because an unproven
    root is not a figure to watch: every writer refuses it, so capture into the
    archive has stopped until the operator marks the tree or remounts the share.
    Sharing `archive.root_problem` with the writers (R9) means this line and the
    refusal a writer prints are the same sentence.

    Never raises and never creates anything: `root_problem` turns every OSError
    into a sentence and only reads, so a nonexistent path is a FAIL line, not a
    traceback and not a new directory.
    """
    if config.archive_root is None:
        return True, "no archive configured"
    problem = archive.root_problem(
        config.archive_root, config.archive_timezone, warehouse_root=config.root
    )
    if problem is not None:
        return False, problem
    marker = config.archive_root / archive.ROOT_MARKER
    return True, f"marker present at {marker}, zone {config.archive_timezone}"


# 2026-11-28, Network_Plan's every-machine design (close.md item 5): what the
# two lines that cannot be checked say while the share is away.
SHARE_AWAY_SKIPPED = "share away: not checked, the archive is not mounted"
HEARTBEAT_FILE = "heartbeat.json"
_REFUSAL_PREFIX = "archive write refused"


def is_share_away(config: Config) -> bool:
    """True when this machine's share is simply not mounted right now.

    The shape a sweep-only mount leaves between sweeps: `archive_root` set,
    `keep_objects` true (the vault holds every refused session), no marker, and
    the root either absent (a laptop's mount point under /Volumes vanishes) or
    an EMPTY folder (a box's root-owned 0555 mount point). Anything else that
    `root_problem` refuses keeps its FAIL: without the vault nothing holds the
    sessions, a non-empty unmarked folder is a real tree waiting for `--init`,
    and a bad marker or a warehouse overlap is a misconfiguration.

    Read-only and never raises: any OSError means "not share away", and the
    ordinary `archive root` FAIL then names it.
    """
    target = config.archive_root
    if target is None or not config.keep_objects:
        return False
    if archive.root_problem(target, config.archive_timezone, warehouse_root=config.root) is None:
        return False
    if layout_problem(target, config.root) is not None:
        return False
    try:
        if not target.exists() and not target.is_symlink():
            return True
        if not target.is_dir():
            return False
        marker = target / archive.ROOT_MARKER
        if marker.exists() or marker.is_symlink():
            return False
        with os.scandir(target) as entries:
            return next(entries, None) is None
    except OSError:
        return False


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def _age(seconds: float) -> str:
    hours = int(max(0.0, seconds) // 3600)
    if hours < 48:
        return _plural(hours, "hour")
    days, rest = divmod(hours, 24)
    return _plural(days, "day") + (f" {_plural(rest, 'hour')}" if rest else "")


def _last_share_write(config: Config) -> tuple[datetime | None, str, str]:
    """(when a sweep last wrote the share, which machine, why None) from the
    LOCAL heartbeat the sweep leaves in `config.root`, never the share's copy.

    `share_written_at` when present (the sweep carries it forward through
    sweeps that could not reach the share); else `at` when that sweep's
    `share` is "written"; else no proof the share was ever written."""
    path = config.root / HEARTBEAT_FILE
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, "", f"no heartbeat at {path}: no sweep has written the share from here"
    except (OSError, ValueError) as exc:  # ValueError: not UTF-8
        return None, "", f"heartbeat unreadable at {path}: {exc}"
    try:
        loaded: object = json.loads(raw)
    except ValueError as exc:
        return None, "", f"heartbeat unreadable at {path}: {exc}"
    if not isinstance(loaded, dict):
        return None, "", f"heartbeat unreadable at {path}: not a JSON object"
    beat = cast("dict[str, object]", loaded)
    machine = beat.get("machine")
    name = machine if isinstance(machine, str) else "this machine"
    carried, at, share = beat.get("share_written_at"), beat.get("at"), beat.get("share")
    if sweep.SHARE_SWEPT in beat:
        # A send left this one: its times are the server's yes, not a write to the share.
        carried, share = beat[sweep.SHARE_SWEPT], None
    if isinstance(carried, str) and (moment := _moment(carried)) is not None:
        return moment, name, ""
    if share == "written" and isinstance(at, str) and (moment := _moment(at)) is not None:
        return moment, name, ""
    return (
        None,
        name,
        f"the last sweep ({at if isinstance(at, str) else 'time unknown'}) could not reach"
        " the share, and the heartbeat holds no proof the share was ever written",
    )


def _heartbeat_unfiled(config: Config) -> int | None:
    """The heartbeat's `unfiled`: catalog heads whose archive folder was not
    current after the last sweep's build (red-team R1, written by the sweep).
    None when absent or unreadable; never raises."""
    try:
        loaded: object = json.loads((config.root / HEARTBEAT_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(loaded, dict):
        return None
    value = cast("dict[str, object]", loaded).get("unfiled")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _refused_since(config: Config, since: datetime | None) -> tuple[int, datetime | None]:
    """(distinct captures refused after `since`, keyed by payload hash, so a
    session that ends twice counts twice; the first such refusal) from
    capture.jsonl's `_log_root_refusal` lines. Counts refusals,
    not what a later sweep filed: the share is not mounted, so nothing here can
    look. Read only in the share-away state, so the Mac never pays for it."""
    try:
        text = (config.root / "logs" / "capture.jsonl").read_text(
            encoding="utf-8", errors="replace"
        )
    except OSError:
        return 0, None
    sessions: set[str] = set()
    first: datetime | None = None
    for line in text.splitlines():
        if _REFUSAL_PREFIX not in line:
            continue
        record = _json_object(line)
        if record is None:
            continue
        message, at, session = record.get("message"), record.get("at"), record.get("session")
        if not isinstance(message, str) or not message.startswith(_REFUSAL_PREFIX):
            continue
        moment = _moment(at if isinstance(at, str) else None)
        if moment is None or (since is not None and moment <= since):
            continue
        sessions.add(session if isinstance(session, str) else line)
        if first is None or moment < first:
            first = moment
    return len(sessions), first


def _share_away_check(config: Config, now: datetime | None = None) -> tuple[bool, str]:
    """The `archive root` line while the share is away (see `is_share_away`).

    ok while a sweep wrote the share within `share_away_days`; a blocking FAIL
    once it has not, or when nothing proves it ever did. The count is of
    captures REFUSED since that write, the only thing visible from
    here while nothing is mounted."""
    moment = now if now is not None else datetime.now(UTC)
    days = config.share_away_days
    limit = _plural(days, "day")
    written, machine, reason = _last_share_write(config)
    count, first = _refused_since(config, written)
    unfiled = _heartbeat_unfiled(config)
    kept = f"{count} capture(s) refused"
    if unfiled:
        kept += f" and {unfiled} the last sweep left unfiled"
    # A FAIL names the path. NOT root_problem's sentence: its "adopt it with
    # `ccw archive --init`" hint is right for a real unmarked tree and wrong
    # here, where an agent following it would mark the empty mount point as an
    # archive and fork the tree (red-team R9, 28 Nov).
    refusal = (
        f"MISSING at {config.archive_root}: the share is not mounted here (no marker,"
        " nothing inside); mount it and let the sweep run, and never adopt an empty"
        " mount point as an archive"
    )
    if written is None:
        return False, (
            f"share away with no proof the share was ever written: {reason}; {kept},"
            f" kept only on this machine (share_away_days = {days}); {refusal}"
        )
    since = (first or written).isoformat()
    age = (moment - written).total_seconds()
    if age > days * 86400:
        return False, (
            f"share away for {_age(age)}: {kept}, kept only on this machine; last share"
            f" write {written.isoformat()} ({machine}), more than {limit} ago"
            f" (share_away_days = {days}); {refusal}"
        )
    return True, (
        f"share away: {kept} and kept locally since {since}; last share write"
        f" {written.isoformat()} ({machine}); FAILs after {limit} with no share write"
    )


def diagnose(
    config: Config,
    home: Path | None = None,
    source: Path | None = None,
) -> Report:
    """Every check, in the order an operator would ask them. A machine that only sends
    (#11540) has its own: nothing here keeps an archive, so no line may speak of one."""
    where = home if home is not None else Path.home()
    walk_root = source if source is not None else where / ".claude" / "projects"
    checks: list[Check] = []

    resolved = shutil.which("ccw")
    checks.append(
        Check(
            "reachable",
            resolved is not None,
            f"ccw resolves to {resolved}" if resolved else "ccw is NOT on PATH",
            blocking=False,
        )
    )

    matches = [
        (c, hook_source)
        for c, root, hook_source in _hook_commands(where)
        if _mentions_ccw(c, root)
    ]
    if matches:
        command, hook_source = matches[0]
        detail = (
            f"SessionEnd capture hook found via {hook_source}: {command}"
            # A session started with its own settings file reads that one instead (#1705).
            " (switched on in ~/.claude/settings.json, the only settings file read here)"
            if hook_source
            else f"SessionEnd capture hook found: {command}"
        )
    else:
        stale = _hooks_with_missing_scripts(where)
        if stale:
            command, missing, hook_source = stale[0]
            via = f" via {hook_source}" if hook_source else ""
            detail = (
                f"capture hook is registered{via} but its script is MISSING: "
                f"{missing} (registered as: {command})"
            )
        else:
            detail = "NO capture hook is registered; sessions are not being captured"
    checks.append(Check("hook", bool(matches), detail))

    if config.send_only:
        return Report((*checks, *_only_sends(config)))

    last = _last_capture(config.root)
    checks.append(
        Check(
            "fired",
            last is not None,
            f"last capture {last}" if last else "capture has NEVER fired on this machine",
        )
    )

    # Ticket 44b: the session figure from the catalog, no tree walk; the
    # sub-agent figure stays with `ccw status` until ticket 44d indexes it.
    # Every folder a plain `ccw sweep` walks (#1709).
    others = config.extra_sources if source is None else ()
    gap = status.uncaptured_gap(config, walk_root, subagents=False, more=others)
    checks.append(Check("uncaptured", True, status.gap_line(gap), blocking=False))

    # One walk for both checks that read it (engage #12800).
    sessions = sweep.source_transcripts(walk_root)[0]
    elsewhere = [path for one in others for path in sweep.source_transcripts(one)[0]]
    count, oldest = _overdue(config, walk_root, [*sessions, *elsewhere])
    checks.append(
        Check(
            "overdue",
            count == 0,
            "nothing overdue"
            if count == 0
            else f"{count} session(s) OVERDUE, oldest last active {oldest}",
        )
    )

    # W-20260930-A28. Right after `overdue` because it is the usual WHY behind it:
    # a sweep that died mid-run. Never blocking, `overdue` owns the FAIL.
    sweep_ok, sweep_detail = _sweep_unfinished(config)
    checks.append(Check("sweep", sweep_ok, sweep_detail, blocking=False))
    # The same for the other two scheduled jobs (review of 71d5aec, 2026-10-10):
    # a repair or archive run that died. Never blocking: the next run redoes it.
    repair_ok, repair_detail = _job_unfinished(
        config, "repair", lambda record, _message: record.get("status") == "repair-summary", None
    )
    checks.append(Check("repair", repair_ok, repair_detail, blocking=False))
    archive_ok, archive_detail = _job_unfinished(
        config,
        "archive",
        lambda _record, message: message.startswith("archive: "),
        archive.ARCHIVE_LOCK,
    )
    checks.append(Check("archive", archive_ok, archive_detail, blocking=False))

    # Ticket 42 #6. Same never-blocking posture as sidecars/history/prompts/
    # companions/reconcile below: whether Claude Code even DISPATCHED to our
    # hook is a different, faster question than `overdue` just above (ticket
    # 41 Finding 4), worth knowing at SessionStart speed, and not itself a
    # broken capture -- sweep does not depend on the hook ever having fired.
    dispatch_ok, dispatch_detail = _dispatch_gap(config, walk_root, where, sessions)
    checks.append(Check("dispatch", dispatch_ok, dispatch_detail, blocking=False))

    # W-20260929-A105: a warning while the next sweep is still expected to
    # re-capture a dead run, blocking once a completed sweep has missed it.
    hook_runs_ok, hook_runs_detail, hook_runs_blocking = _hook_unfinished(config, where)
    checks.append(
        Check("hook runs", hook_runs_ok, hook_runs_detail, blocking=hook_runs_blocking)
    )

    # 2026-11-28: a sweep-only share that is simply not mounted. `desync` and
    # `unreadable` read folders on the share, so they cannot be checked and
    # would FAIL on every one; the `archive root` line owns the verdict.
    away = is_share_away(config)
    checked, problems, pending, first_problem, render_only = (
        (0, 0, 0, None, False) if away else _desync_full(config)
    )
    pending_suffix = f", {pending} pending render(s)" if pending else ""
    if away:
        desync_detail = SHARE_AWAY_SKIPPED
    elif config.archive_root is None:
        desync_detail = "no archive configured"
    elif checked == 0:
        desync_detail = "no archived sessions yet"
    elif problems == 0:
        desync_detail = (
            f"0 problems{pending_suffix} in the {checked} most recently captured folder(s)"
            f" {_QUICK_NOTE}"
        )
    else:
        desync_detail = (
            f"{problems} problem(s){pending_suffix} in the {checked} most recently captured"
            f" folder(s) {_QUICK_NOTE}, e.g. {first_problem}"
            + ("; fix: ccw repair" if render_only else "")
        )
    checks.append(Check("desync", problems == 0, desync_detail))

    # W-20261001-A56. BLOCKING for VISIBLE heads only: each one makes `ccw
    # build` fail every night until it is fixed, and once fixed the figure
    # returns to 0, so it cannot become a permanent banner. A missing HIDDEN
    # head is never read by build and can be permanent (two data files that
    # once shared one bare `session` folder), so it is reported only.
    checked_uuidless, visible_missing, hidden_missing, example = (
        (0, 0, 0, None) if away else _unreadable(config)
    )
    hidden_note = (
        f"; {hidden_missing} hidden (never built, reported only)" if hidden_missing else ""
    )
    if away:
        unreadable_detail = SHARE_AWAY_SKIPPED
    elif visible_missing:
        unreadable_detail = (
            f"{visible_missing} visible session(s) not at their archive path, so ccw build"
            f" fails on each, e.g. {example}{hidden_note}"
        )
    else:
        unreadable_detail = (
            f"0 of {checked_uuidless} uuid-less head(s) missing from their archive path"
            f"{hidden_note}"
        )
    checks.append(Check("unreadable", visible_missing == 0, unreadable_detail))

    # Ticket 38, ruling (e). NEVER BLOCKING, and that is the decision rather than
    # a softness: an unarchived sibling is worth knowing about and is not a broken
    # capture, so it must not move the exit code that `ccw-freshness-check.py`
    # escalates on. It is also the ticket 24.7 lesson applied - this machine's
    # `Uncaptured` figure sits permanently at 250-350 on a healthy install, and a
    # chronic red banner is one nobody reads. The interruption is `notify.alert`,
    # fired once per NEW anomaly, not this line.
    #
    # TICKET 44b: the figure is CORPUS-WIDE still, but the walk that produces it
    # now runs inside `ccw sweep` (`status.write_coverage`), and this line
    # reports the last sweep's answer with its age. Two file opens per folder
    # at every SessionStart (this line and `prompts` below) were 62k of doctor's
    # 292k archive calls on the real tree; over a network share that alone is
    # minutes. "as of <when>" is what keeps a stale sweep from reading as clean.
    coverage = status.read_coverage(config)
    if config.archive_root is None:
        sidecars_ok, sidecars_detail = True, status.sidecar_line(
            status.sidecar_gap(config, walk_root)
        )
    elif coverage is None:
        sidecars_ok = True
        sidecars_detail = (
            "not measured yet: the next ccw sweep writes logs/coverage.json"
        )
    else:
        sidecars_ok = coverage.sidecars.notices == 0
        sidecars_detail = f"{status.sidecar_line(coverage.sidecars)} (as of {coverage.at})"
    checks.append(Check("sidecars", sidecars_ok, sidecars_detail, blocking=False))

    # Ticket 39c. Same never-blocking posture as `sidecars` just above, and the
    # same reason: worth knowing, not a broken capture.
    history_ok, history_detail = _history_staleness(config, where)
    checks.append(Check("history", history_ok, history_detail, blocking=False))

    # Ticket 39f. Same never-blocking posture as `sidecars`/`history` above:
    # corpus-wide coverage of prompts.jsonl (39d) and referenced paste-cache
    # files (39e) is worth knowing, and is not itself a broken capture.
    # Same ticket 44b shape as `sidecars`: the last sweep's corpus-wide figure.
    if config.archive_root is None:
        prompts_detail = status.paste_line(status.paste_gap(config))
    elif coverage is None:
        prompts_detail = "not measured yet: the next ccw sweep writes logs/coverage.json"
    else:
        prompts_detail = f"{status.paste_line(coverage.prompts)} (as of {coverage.at})"
    checks.append(Check("prompts", True, prompts_detail, blocking=False))

    # Ticket 37 Part B. Same never-blocking posture as `sidecars`/`history`/
    # `prompts` above: a stalled detached companions child is worth knowing
    # about and is not itself a broken capture (the session's archive JSONL
    # and catalog row are already safe by the time this child would run).
    companions_ok, companions_detail = _companions_stalled(config)
    checks.append(Check("companions", companions_ok, companions_detail, blocking=False))

    # Ticket 42 #5. Same never-blocking posture as sidecars/history/prompts/companions
    # above: a permanently-lost session is worth knowing about, and this LINE is not
    # itself a broken capture (the loss already happened; nothing here can undo it).
    # Deliberately the CHEAP reader (reconcile.known_unrecoverable_count), never the
    # source/archive/catalog cross-check -- see that function's own docstring for why
    # this hot SessionStart path must not risk a repeat of ticket 41 Finding 1's timeout.
    reconcile_count, reconcile_latest = reconcile.known_unrecoverable_count(config)
    reconcile_detail = (
        "0 session(s) on record as unrecoverable"
        if reconcile_count == 0
        else (
            f"{reconcile_count} session(s) on record as unrecoverable,"
            f" most recent {reconcile_latest}"
        )
    )
    checks.append(Check("reconcile", True, reconcile_detail, blocking=False))

    # Ticket 44a. BLOCKING: see `_archive_root_check`.
    root_ok, root_detail = _share_away_check(config) if away else _archive_root_check(config)
    checks.append(Check("archive root", root_ok, root_detail))

    checks.append(_install_check())

    # #11540: the machine was told to only send and cannot, so it still archives. A
    # second writer where nobody expects one, so it FAILs.
    refused = config.send_only_problem
    if refused is None and config.files_unread and sweep.was_send_only(config.root):
        refused = "a config file cannot be read, and this machine only sent until now"
    if refused is not None:
        checks.append(
            Check(
                "send only",
                False,
                f"refused: {refused}; until that is mended this machine"
                " sends nothing it was told to, and keeps its sessions in its own old"
                f" archive ({config.archive_root})",
            )
        )
    # #11540: only on a machine that sends; never blocking, whatever it says.
    sent = sending.doctor_line(config)
    if sent is not None:
        checks.append(Check("send", *sent, blocking=False))

    checks += [_locks_check(config), _config_check(config)]
    return Report(tuple(checks))


def _only_sends(config: Config) -> list[Check]:
    """The checks of a machine that only sends (#11540, stage 3), after the hook's. It is
    well when the server said yes lately. Nothing is asked over the network: the server's
    own state is `ccw health`'s."""
    found = sending.health(config)
    checks = [
        Check("uncaptured", True, found.waiting, blocking=False),
        Check("overdue", *found.overdue),
        Check(
            "archive root",
            True,
            "on the server; ask it with `ccw health`. This machine only sends (send_only)",
            blocking=False,
        ),
        _install_check(),
    ]
    if config.ask_problem is not None:
        checks.append(
            Check("ask", False, f"the server cannot be asked anything: {config.ask_problem}")
        )
    return [*checks, Check("send", *found.send), _locks_check(config), _config_check(config)]


def _install_check() -> Check:
    module = Path(cc_warehouse.__file__).parent
    return Check(
        "install",
        True,
        install_detail(
            install_mode(module), module, buildinfo.read(), cc_warehouse.__version__
        ),
        blocking=False,
    )


def _locks_check(config: Config) -> Check:
    # W-20260929-A84: which locks some process holds right now (kernel flocks,
    # probed without taking them). Informational, never blocking. It exists
    # so the deploy step "reinstall ccw only when no batch is running" can be
    # checked by eye: a ccw from before A84 writes PID files and a ccw from
    # after takes flocks, and the two do not see each other's locks.
    held = store.held_lock_names(config.root)
    return Check(
        "locks",
        True,
        f"held: {', '.join(held)} (a batch or capture is running)" if held else "none held",
        blocking=False,
    )


def _config_check(config: Config) -> Check:
    return Check(
        "config",
        True,
        f"root={config.root} archive_root={config.archive_root}"
        f" zone={config.archive_timezone} keep_objects={config.keep_objects}"
        f" keep_projections={config.keep_projections}"
        + (" send_only=True" if config.send_only else ""),
        blocking=False,
    )


# --- the archive a server keeps (`ccw health`) -----------------------------------------

# A nightly sweep, and half a day for one that ran late.
SWEEP_LIMIT = 36 * 3600.0


def archive_health(config: Config) -> Report:
    """Whether the archive this machine keeps is being kept (#11540, stage 3): its marker,
    and its own nightly sweep. It has no capture hook, so none is asked for. The login
    that answers sees no session folder, and none is looked at."""
    root = config.archive_root
    if root is None:
        return Report((Check("archive root", False, "this machine keeps no archive"),))
    checks = [Check("archive root", *_archive_root_check(config))]
    beat: dict[str, object] = {}
    try:
        beat = _json_object((root / archive.HEARTBEAT_REMOTE).read_text("utf-8")) or {}
        why = "its last sweep left a note that cannot be read"
    except FileNotFoundError:
        why = "no sweep has finished here"
    except (OSError, ValueError) as exc:
        why = f"its last sweep's note cannot be read: {type(exc).__name__}"
    at = beat.get("at")
    moment = _moment(at if isinstance(at, str) else None)
    if moment is None:
        checks.append(Check("sweep", False, why))
    else:
        age = (datetime.now(UTC) - moment).total_seconds()
        if age < -sending.AHEAD_LIMIT:
            ok, said = False, "the last sweep is dated in the future, so a clock was wrong"
        else:
            ok, said = age < SWEEP_LIMIT, f"the last sweep finished {_age(age)} ago"
        checks.append(Check("sweep", ok, said))
        counts = [
            f"{value} {word}"
            for key, word in (
                ("items", "looked at"),
                ("stored", "stored"),
                ("failed", "failed"),
                ("unfiled", "with no current folder"),
            )
            if isinstance(value := beat.get(key), int)
        ]
        # Said and not judged: one bad file must not hide that the rest is kept.
        checks.append(Check("counts", True, "in that sweep: " + ", ".join(counts), False))
    checks.append(
        Check("version", True, f"ccw {cc_warehouse.__version__}", blocking=False)
    )
    return Report(tuple(checks))


def archive_health_text(report: Report) -> str:
    end = "being kept" if report.ok else "NOT being kept"
    return "\n".join([*_check_lines(report), "", f"health: the server's archive is {end}"])


def _check_lines(report: Report) -> list[str]:
    return [
        f"  {'ok ' if check.ok else 'FAIL' if check.blocking else '   '} "
        f"{check.name:<11} {check.detail}"
        for check in report.checks
    ]


def report_text(report: Report) -> str:
    lines = _check_lines(report)
    lines.append("")
    lines.append("doctor: capture is working" if report.ok else "doctor: capture is NOT working")
    return "\n".join(lines)
