"""Compare the Mac's archive with the server's, once a night (#11540, stage 2).

Both archives are made from the same Claude files, by two sweeps. Every file of both
is read and hashed; a difference is one of 11 harmless kinds, each with its own test
and its own count, or it is unexplained. A night is clean when nothing is unexplained
and everything around the compare went well, and the count of clean nights in a row
starts again at 0 when one is not.

WHAT IS MISSING HERE IS NEVER GUESSED AT. A file the server alone holds is harmless
only when a list the machine sent, and the server's intake confirmed, names its bytes:
a planted session would look just like one the Mac's own sweep missed. A folder that
cannot be read, or two ccw versions, is a night that is not clean.

READ-ONLY toward both archives and the machine's folder (`intake.py`). The one file it
writes is `nights.json`, in a folder of its own.
"""

import hashlib
import io
import json
import os
import re
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from cc_warehouse import (
    archive,
    build,
    external,
    intake,
    parallel,
    send,
    session_list,
    sidecars,
    store,
)
from cc_warehouse.owner_lines import is_owner_line
from cc_warehouse.parser import parse_session

# --- the harmless kinds, in the order the night's line prints them ---------------------

OPEN = "still open"
OWNER = "account-owner lines"
MORE = "server has more"
NOTES = "ccw's own notes"
MEMORY = "older memory versions"
DATES = "file dates"
REPLACED = "rewritten files, the Mac has the older"
SPENT = "older compaction drafts only the Mac has"
COPY_REAL_NAME = "copies not sent, refused real name"
COPY_UNNAMED = "copies not sent, no transcript names it"
COPY_PACKED = "copies not sent, transcript is packed"
TWIN = "packed twins"
OTHER_HOME = "from a home not sent"
KINDS = (
    OPEN,
    OWNER,
    MORE,
    NOTES,
    MEMORY,
    DATES,
    REPLACED,
    SPENT,
    COPY_REAL_NAME,
    COPY_UNNAMED,
    COPY_PACKED,
    TWIN,
    OTHER_HOME,
)
_COPY_KINDS = {
    send.REFUSED_REAL_NAME: COPY_REAL_NAME,
    send.UNNAMED: COPY_UNNAMED,
    send.PACKED: COPY_PACKED,
}

# --- why a difference is unexplained ---------------------------------------------------

SERVER_LACKS = "the server lacks it"
SERVER_LACKS_LINES = "the server lacks lines the Mac holds"
ELSEWHERE = "the other side has this session in another folder"
BOTH_LACK = "each side holds a line the other lacks"
NO_LIST = "only the server has it, and no confirmed list names it"
LOST = "the server held it on an earlier night, and lacks it now"
CLASH = "the server was sent two copies, each with a line the other lacks"
NOT_CLEARED = "still behind, and it did not move since the night before"
DIFFERS = "the two copies differ"
PAGES_DIFFER = "its pages do not follow from its transcript"
PACKED_DIFFERS = "a packed file that differs from its plain twin"
PACKED_UNREAD = "a packed file nothing here can read"
# Four that ordinary work is expected to make, and no kind covers. They are unexplained
# like the rest, and counted apart to show whether a kind is needed (agreed 2026-12-26).
# The first real night showed that for REWRITTEN: two kinds take what can be proved of it
# (2027-01-02), and what is left here is what could not.
TWO_MOMENTS = "side files caught at two moments"
REWRITTEN = "files rewritten between the sweeps"
AFTER_SEND = "filed on the Mac after the send"
SHARED_MEMORY = "memory in another folder of its project"
EXPECTED = (TWO_MOMENTS, REWRITTEN, AFTER_SEND, SHARED_MEMORY)

# --- why a night is not clean ----------------------------------------------------------

NO_ARCHIVE = "an archive was not there"
NO_HEARTBEAT = "a sweep's own record could not be read"
SWEEP_FAILED = "a sweep ended with failures"
SWEEP_LATE = "the Mac's sweep did not end in time"
NO_MEMORY = "the record of earlier nights could not be read"
SWEEP_ORDER = "the server's sweep began before the Mac's had ended"
NO_RECEIPT = "no receipt for a send between the two sweeps"
SEND_PART = "no whole send that began after the Mac's sweep ended"
SEND_FAILED = "a receipt says a file is not held"
TWO_VERSIONS = "the two sides ran different ccw versions"
NEW_VERSION = "the ccw version changed during the count"
MOVED = "an archive changed while it was compared"
UNREAD = "a folder could not be read"
UNEXPLAINED = "a difference nothing explains"
ALREADY_NOT = "this night was already counted as not clean"

STATE_FILE = "nights.json"
CATALOG_COPY = "_catalog-backup.sqlite"
ORIGIN_FILE = "origin.json"
_FORMAT = 1
# The sweep that decides begins at 2:00 AM. One that ends after this hour is another.
_LAST_HOUR = 11
_KEEP_NIGHTS = 120
_NAMES_ON_THE_LINE = 5
_MAC = "mac"
_SERVER = "server"
_JSONL = ".jsonl"
_ZST = ".zst"
_MANIFEST = "manifest.json"
_PAGES: frozenset[str] = frozenset(archive.GENERATED_NAMES) - {_MANIFEST}
_SNAPSHOTS = f"{archive.NOT_SESSIONS_LABEL}/{archive.HISTORY_SNAPSHOTS_DIR}/"
_MARKERS = f"{archive.NOT_SESSIONS_LABEL}/{archive.DIRTY_DIR}/"
_NOTE_FILES = frozenset(
    {archive.HEARTBEAT_REMOTE, session_list.FILE, CATALOG_COPY, f"{CATALOG_COPY}.tmp"}
)
# Files with one name that are written over, so the later sweep has the later one.
_REWRITTEN = frozenset(
    {
        archive.CUSTOM_TITLE_FILE,
        archive.CLASSIFIER_ERROR_FILE,
        archive.PRECOMPACT_FILE,
        archive.SIDECAR_NOTICE,
        archive.PROJECT_JSON,
        "meta.json",
    }
)
_PRECOMPACT = frozenset({archive.PRECOMPACT_FILE, archive.PRECOMPACT_HISTORY_DIR})
# The server holds these for good, and a kind can excuse that it lacks one.
_HELD_BY_NAME = frozenset({archive.FILE_HISTORY_DIR, *_PRECOMPACT})
# What `archive` puts in the name of a second version of a side file.
_VERSION_MARK = re.compile(r"\.[0-9a-f]{12}(?=(\.[^./]*)?$)")
# Files ccw writes beside others, saying nothing of their own.
_FOLLOWERS = frozenset(
    {archive.SIDECAR_NOTICE, "orphan.json", "stranded.json", archive.PROJECT_JSON}
)


@dataclass(frozen=True)
class Unexplained:
    """One file (or a folder's pages) that nothing explains. `name` is its session's
    folder, or its own path outside one."""

    name: str
    file: str
    why: str


@dataclass(frozen=True)
class NotClean:
    """`why` is one of the fixed texts above, safe for a phone; `detail` is not."""

    why: str
    detail: str = ""


@dataclass(frozen=True)
class Night:
    """What one night's compare came to."""

    night: date | None
    in_a_row: int
    versions: tuple[str, str]
    sessions: int
    counts: Mapping[str, int]
    left_out: int
    # What each sweep said is not filed yet, -1 when it did not say.
    unfiled: tuple[int, int]
    unexplained: tuple[Unexplained, ...]
    reasons: tuple[NotClean, ...]

    @property
    def clean(self) -> bool:
        return not self.reasons

    def _start(self) -> str:
        day = self.night.isoformat() if self.night else "no date"
        return f"{day}, clean {'yes' if self.clean else 'no'}, {self.in_a_row} in a row"

    def line(self) -> str:
        """The night's one line, for the server and the Mac: it holds names."""
        mac, server = self.versions
        parts = [
            self._start(),
            f"ccw {mac or '?'} on the Mac and {server or '?'} on the server",
            f"{self.sessions} sessions compared",
            *(f"{kind} {self.counts.get(kind, 0)}" for kind in KINDS),
            f"left out {self.left_out}",
            "not filed " + " and ".join("?" if n < 0 else str(n) for n in self.unfiled),
            f"unexplained {len(self.unexplained)}",
        ]
        found = Counter(one.why for one in self.unexplained)
        parts += [f"of them {why} {found[why]}" for why in EXPECTED]
        if self.unexplained:
            names = list(dict.fromkeys(one.name for one in self.unexplained))
            parts.append("first unexplained: " + "; ".join(names[:_NAMES_ON_THE_LINE]))
        if self.reasons:
            whys = [f"{one.why} ({one.detail})" if one.detail else one.why for one in self.reasons]
            parts.append("not clean: " + "; ".join(whys))
        return "".join(char if char.isprintable() else "?" for char in ", ".join(parts))

    def phone_line(self) -> str:
        """Counts and fixed words only: never a session's name, never a path."""
        whys = list(dict.fromkeys(one.why for one in self.reasons))
        end = f": {'; '.join(whys)}" if whys else ""
        return (
            f"{self._start()}, {self.sessions} sessions,"
            f" {len(self.unexplained)} unexplained{end}"
        )


# --- reading ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _File:
    path: Path
    size: int
    mtime: int
    sha256: str


@dataclass(frozen=True)
class _Folder:
    """One session folder of one side. Pages are named, never read."""

    path: Path
    files: dict[str, _File]
    pages: frozenset[str]
    manifest: dict[str, object] | None
    left_out: int


@dataclass
class _Tree:
    """Where everything is in one archive: `folders` are session folders, `loose` is
    every file outside them, so nothing in the archive goes unlooked at."""

    folders: dict[str, Path] = field(default_factory=dict[str, Path])
    loose: dict[str, Path] = field(default_factory=dict[str, Path])
    left_out: int = 0


def _skipped(name: str) -> bool:
    return name in sidecars.IGNORED or store.is_temp_name(name)


def _files_under(top: Path, rel: str = "") -> Iterator[tuple[str, Path]]:
    """Every plain file under `top`. Raises OSError for anything it cannot follow
    down: a part that was not looked at must never read as the same."""
    with os.scandir(top) as found:
        entries = sorted(found, key=lambda entry: entry.name)
    for entry in entries:
        name = f"{rel}{entry.name}"
        if entry.is_dir(follow_symlinks=False):
            yield from _files_under(Path(entry.path), f"{name}/")
        elif entry.is_file(follow_symlinks=False):
            yield name, Path(entry.path)
        else:
            raise OSError(f"not a plain file: {entry.path}")


def _hashed(path: Path) -> _File:
    found = path.lstat()
    return _File(path, found.st_size, int(found.st_mtime), store.sha256_file(path))


def _is_page(rel: str) -> bool:
    parts = rel.split("/")
    return parts[-1] in _PAGES and (
        len(parts) == 1 or (len(parts) == 3 and parts[0] == archive.SUBAGENTS_DIR)
    )


def _read_folder(path: Path | None) -> _Folder | None:
    if path is None:
        return None
    files: dict[str, _File] = {}
    pages: set[str] = set()
    manifest: dict[str, object] | None = None
    left_out = 0
    for rel, file in _files_under(path):
        if _skipped(file.name):
            left_out += 1
        elif _is_page(rel):
            pages.add(rel)
        elif rel == _MANIFEST:
            manifest = send.as_row(json.loads(file.read_bytes()))
        else:
            files[rel] = _hashed(file)
    return _Folder(path, files, frozenset(pages), manifest, left_out)


def _tree(root: Path, unread: Callable[[str, Exception], None]) -> _Tree:
    out = _Tree()

    def loose(top: Path, rel: str) -> None:
        try:
            for name, path in _files_under(top, rel):
                if _skipped(path.name):
                    out.left_out += 1
                else:
                    out.loose[name] = path
        except OSError as exc:
            unread(rel, exc)

    def entries(top: Path, rel: str) -> Iterator[tuple[str, Path]]:
        """The folders in `top`; its files are loose."""
        try:
            with os.scandir(top) as found:
                listed = sorted(found, key=lambda entry: entry.name)
        except OSError as exc:
            unread(rel or str(root), exc)
            return
        for entry in listed:
            if entry.is_dir(follow_symlinks=False):
                yield entry.name, Path(entry.path)
            elif not entry.is_file(follow_symlinks=False):
                unread(f"{rel}{entry.name}", OSError("not a plain file"))
            elif _skipped(entry.name):
                out.left_out += 1
            else:
                out.loose[f"{rel}{entry.name}"] = Path(entry.path)

    for label, top in entries(root, ""):
        if label in build.RESERVED_LABELS:
            loose(top, f"{label}/")
            continue
        for name, path in entries(top, f"{label}/"):
            if name in build.RESERVED_IN_LABEL:
                loose(path, f"{label}/{name}/")
            else:
                out.folders[f"{label}/{name}"] = path
    return out


def _read_both[T](
    keys: Iterable[str], one: Callable[[str], T], unread: Callable[[str, Exception], None]
) -> Iterator[tuple[str, T]]:
    """`one` for every key, read 16 at a time and handed back in order. A reader only
    hashes, a block at a time; whatever compares bytes does it here, one pair at once."""
    for chunk in parallel.chunks(sorted(keys)):
        for key, read in zip(chunk, parallel.map_reads(one, chunk), strict=True):
            try:
                yield key, read.get()
            except (OSError, ValueError, RecursionError) as exc:
                unread(key, exc)


# --- what the machine sent, and the intake confirmed -----------------------------------


def _tail_of(path: str) -> list[str]:
    """A listed path without its home's name."""
    return path.split("/")[1:]


def _receipts(place: Path) -> dict[str, dict[str, object]]:
    data = intake.receipt_bytes(place)
    if data is None:
        return {}
    rows = [send.as_row(one) for one in send.as_rows(send.as_row(json.loads(data))["receipts"])]
    return {send.as_text(row.get("batch")): row for row in rows}


def _not_held(receipt: Mapping[str, object]) -> set[str]:
    """The files of a batch its receipt says the server does not hold."""
    rows = [send.as_row(one) for one in send.as_rows(receipt.get("files"))]
    return {send.as_text(row.get("path")) for row in rows if row.get("held") is not True}


class _Sent:
    """The bytes the server may hold and the Mac's archive may lack: those on the list
    of a batch in done/, whose receipt said held.

    A batch with a list is moved to done/ only after its receipt was written, and the
    server keeps the last 50 receipts. For an older batch the file itself is asked:
    the intake put it in keep/ or older/ only after its bytes matched the list, so the
    same bytes there now say what the receipt said."""

    def __init__(
        self, place: Path, receipts: Mapping[str, dict[str, object]], tonight: str = ""
    ) -> None:
        self.place = place
        # Batches made since the Mac's sweep began have names from here on.
        self.tonight = tonight
        self.keep = place / intake.KEEP_DIR
        # sha256 -> path -> whether a receipt that is still here said held
        self._listed: dict[str, dict[str, bool]] = {}
        self._memory: dict[str, tuple[str, str]] = {}  # path -> its last hash, and batch
        # a file with one name that is written over -> each hash, and its last batch
        self._versions: dict[str, dict[str, str]] = {}
        # a path some receipt refused -> the batches that did bring it
        self._refused: dict[str, set[str]] = {
            path: set() for row in receipts.values() for path in _not_held(row)
        }
        self.last_batch = ""
        # when a send began, and how many batches it has -> its batches here, by number
        self._sends: dict[tuple[str, int], dict[int, str]] = {}
        self._prompts: list[dict[str, bytes]] | None = None
        self._copies: list[send.Copies] | None = None
        done = place / intake.DONE_DIR
        for folder in sorted(done.iterdir()) if done.is_dir() else []:
            self._take(folder, receipts.get(folder.name.partition(".")[0]))

    def _take(self, folder: Path, receipt: dict[str, object] | None) -> None:
        try:
            data = (folder / send.LIST_FILE).read_bytes()
            made = send.read_list(data)
        except (FileNotFoundError, ValueError):
            return  # a batch that was cut, or whose receipt said it could not be used
        if made.batch != folder.name.partition(".")[0]:
            return
        self.last_batch = max(self.last_batch, made.batch)
        self._sends.setdefault((made.began or made.made, made.of), {})[made.number] = made.batch
        not_held: set[str] = set()
        if receipt is not None:
            if receipt.get("error") or receipt.get("list_sha256") != store.sha256_hex(data):
                return
            not_held = _not_held(receipt)
        for one in made.files:
            if one.path in not_held or send.refusal(one.path):
                continue
            if one.path in self._refused:
                self._refused[one.path].add(made.batch)
            paths = self._listed.setdefault(one.sha256, {})
            paths[one.path] = paths.get(one.path, False) or receipt is not None
            if _tail_of(one.path)[2:3] == [send.MEMORY_DIR]:
                self._memory[one.path] = (one.sha256, made.batch)
            if _written_over(one.path.rpartition("/")[2]) in _REWRITTEN:
                self._versions.setdefault(one.path, {})[one.sha256] = made.batch

    def held(self, sha256: str, wanted: Callable[[list[str]], bool]) -> bool:
        """True when a confirmed list names these bytes at a path `wanted` accepts."""
        return any(
            wanted(_tail_of(path)) and (sure or self._here(path, sha256))
            for path, sure in self._listed.get(sha256, {}).items()
        )

    def whole_send(self, after: datetime, among: Collection[str]) -> bool:
        """True when every batch of one send that began at or after `after` is in `among`."""
        for (began, of), batches in self._sends.items():
            try:
                when = datetime.fromisoformat(began)
            except ValueError:
                continue  # the machine wrote it, so it may say anything
            if (
                of >= 1
                and when.tzinfo is not None
                and when >= after
                and all(batches.get(number) in among for number in range(1, of + 1))
            ):
                return True
        return False

    def came_later(self, path: str, batch: str, among: Collection[str]) -> bool:
        return any(one > batch and one in among for one in self._refused.get(path, ()))

    def _here(self, path: str, sha256: str) -> bool:
        for folder, rel in (
            (self.keep, path),
            (self.place / intake.OLDER_DIR, f"{path}/{sha256[:16]}"),
        ):
            file = folder / rel
            if send.inside(folder, rel) and file.is_file() and store.sha256_file(file) == sha256:
                return True
        return False

    def newest_memory(
        self, sha256: str, wanted: Callable[[list[str]], bool], since: str = ""
    ) -> bool:
        """True when these bytes are what the last list naming this memory file said,
        and that list is no older than `since`."""
        return any(
            newest == sha256 and batch >= since and wanted(_tail_of(path))
            for path, (newest, batch) in self._memory.items()
        )

    def replaced(self, old: str, new: str, wanted: Callable[[list[str]], bool]) -> bool:
        """True when the machine sent `new` for one file since its own sweep began, and
        did not send `old` for it in that batch or later: `new` is the later version. A
        batch that came after the server's sweep changes nothing."""
        return any(
            (batch := versions.get(new, "")) >= (self.tonight or "0")
            and versions.get(old, "") < batch
            and wanted(_tail_of(path))
            for path, versions in self._versions.items()
        )

    def _homes(self) -> list[Path]:
        return sorted(p for p in self.keep.iterdir() if p.is_dir()) if self.keep.is_dir() else []

    def prompts(self, session: str, data: bytes) -> bool:
        """A session's prompts are cut from the prompt history, so no list names them:
        they are proved by the history that is."""
        if self._prompts is None:
            self._prompts = []
            for home in self._homes():
                history = home / send.HISTORY_FILE
                if history.is_file():
                    whole = history.read_bytes()
                    if self.held(store.sha256_hex(whole), lambda t: t == [send.HISTORY_FILE]):
                        self._prompts.append(archive.split_history_by_session(whole))
        return any(one.get(session, b"").startswith(data) for one in self._prompts)

    def copy_kind(self, session: str, name: str) -> str | None:
        """Why the machine did not send this copy of a file Claude changed, by the
        sender's own rule asked of the transcripts that did arrive. None when it was
        sent, or should have been."""
        if self._copies is None:
            self._copies = [send.Copies(send.Home(p.name, p)) for p in self._homes()]
        rel = f"{external.FILE_HISTORY_DIR}/{session}/{name}"
        found: set[str] = set()
        for copies in self._copies:
            if os.path.lexists(copies.home.path / rel):
                return None
            why = copies.why(rel)
            if why is None and session in copies.packed:
                why = send.PACKED  # packed after its transcript was sent
            if why not in _COPY_KINDS:
                return None
            found.add(why)
        # Another home that never had the session also says that nothing names it.
        found = found - {send.UNNAMED} or found
        return _COPY_KINDS[found.pop()] if len(found) == 1 else None


# --- judging ---------------------------------------------------------------------------


def _lines(source: Path | bytes, owners: list[bytes]) -> Iterator[bytes]:
    """A copy's lines, one held at a time: two copies of the largest transcript, whole,
    are most of the memory the server gives this. Account-owner lines go to `owners`."""
    with source.open("rb") if isinstance(source, Path) else io.BytesIO(source) as handle:
        for line in handle:
            if is_owner_line(line.rstrip(b"\n")):
                owners.append(line)
            else:
                yield line


def _cut_line(tail: bytes) -> bool:
    """True for a last line still being written. A whole one that only lacks its line
    end is a line like any other."""
    try:
        json.loads(tail)
    except RecursionError:
        return False
    except ValueError:
        return bool(tail)
    return False


def _behind(mac: Path | bytes, server: Path | bytes) -> tuple[str | None, bool]:
    """Which copy is an exact start of the other, account-owner lines and a cut last line
    aside: "" when they say the same, None when neither is. And whether the owner lines
    met on the way differ. A start holds at least one whole line: an empty file starts
    everything and says nothing."""
    owners: tuple[list[bytes], list[bytes]] = ([], [])
    ours, theirs = _lines(mac, owners[0]), _lines(server, owners[1])
    whole = False

    def ends(line: bytes | None, other: bytes | None) -> bool:
        if line is None:
            return True
        cut = not line.endswith(b"\n")
        return cut and (_cut_line(line) or (other or b"").startswith(line))

    while True:
        one, two = next(ours, None), next(theirs, None)
        if one is None and two is None:
            return "", owners[0] != owners[1]
        if one == two:
            whole = whole or (one or b"").endswith(b"\n")
            continue
        side = _MAC if ends(one, two) else _SERVER if ends(two, one) else None
        return (side if whole else None), owners[0] != owners[1]


def _has_every_line(whole: Path, part: Path) -> bool:
    """`owner_lines.has_every_line`, read from disk a line at a time."""
    rest = (line.rstrip(b"\n") for line in _lines(whole, []) if line != b"\n")
    for line in _lines(part, []):
        if not line.endswith(b"\n"):
            return next(rest, b"").startswith(line)
        if line != b"\n" and line[:-1] not in rest:
            return False
    return True


def _grows(rel: str) -> bool:
    parts = rel.split("/")
    if parts[0] == archive.MODEL_CALLS_DIR:
        return True
    depth = {archive.SUBAGENTS_DIR: 3, archive.ORPHAN_LABEL: 4}.get(parts[0], 1)
    return len(parts) == depth and rel.endswith(_JSONL)


def _after_stamp(folder: str) -> str:
    """The session or agent a folder is named for, after its time."""
    return folder.partition("_")[2]


def _names(part: str, token: str) -> bool:
    # A sub-agent's file has a word and a hyphen before its id.
    after_a_word = part.partition(".")[0].partition("-")[2]
    return token in (part, after_a_word) or part.startswith((f"{token}.", f"{token}-"))


def _from(rel: str, tokens: Collection[str]) -> Callable[[list[str]], bool]:
    """Which sent paths a file of the archive can have come from."""
    parts = rel.split("/")
    if parts[0] == archive.PASTES_DIR:
        return lambda sent: sent == [send.PASTE_DIR, *parts[1:]]
    if _grows(rel) and parts[0] != archive.MODEL_CALLS_DIR:
        # Its own bytes say which session it is, whatever the file was called.
        return lambda sent: sent[0] == send.PROJECTS_DIR and sent[-1].endswith(_JSONL)
    return lambda sent: any(_names(part, token) for part in sent for token in tokens)


def _memory_parts(rel: str) -> tuple[str, list[str]] | None:
    """(`_memory` or `_memory-history`, the path below it) for a memory file."""
    parts = rel.split("/")
    at = 3 if parts[0] == archive.NOT_SESSIONS_LABEL else 1
    if len(parts) > at + 1 and parts[at] in build.RESERVED_IN_LABEL:
        return parts[at], parts[at + 1 :]
    return None


def _memory_path(below: list[str]) -> Callable[[list[str]], bool]:
    shared = below[0].startswith(archive.MEMORY_SHARED_PREFIX)
    source = below[0].removeprefix(archive.MEMORY_SHARED_PREFIX) if shared else None
    rest = below[1:] if shared else below

    def wanted(sent: list[str]) -> bool:
        return (
            sent[0] == send.PROJECTS_DIR
            and sent[2:] == [send.MEMORY_DIR, *rest]
            and (source is None or build.component(sent[1]) == source)
        )

    return wanted


def _written_over(name: str) -> str:
    """What the archive calls a file Claude Code writes over, by the name it was sent
    with: a sub-agent's `agent-<id>.meta.json` is `meta.json` in its own folder."""
    return "meta.json" if name.endswith(".meta.json") else name


@dataclass(frozen=True)
class _Draft:
    """A compaction Claude Code worked out ahead of time: when, and after which line."""

    made: datetime
    after: str


def _draft(file: _File, session: str) -> _Draft | None:
    """What a draft says of itself, when it is one of this session's. None for anything
    else."""
    try:
        row = send.as_row(json.loads(file.path.read_bytes()))
        made = datetime.fromisoformat(send.as_text(row.get("createdAt")))
    except (ValueError, RecursionError):
        return None
    after = send.as_text(row.get("precomputedAtUuid"))
    mine = made.tzinfo is not None and after and row.get("sessionId") == session
    return _Draft(made, after) if mine else None


def _compacted_after(transcript: Path, draft: _Draft, session: str) -> bool:
    """True when this session was compacted after the draft: later by the clock, and
    further down the transcript than the line the draft was made at. A line another
    session left here names that session, and does not count."""
    reached = False
    with transcript.open("rb") as lines:
        for line in lines:
            if (b"compact_boundary" if reached else draft.after.encode()) not in line:
                continue
            try:
                row = send.as_row(json.loads(line))
                if not reached:
                    reached = row.get("uuid") == draft.after
                    continue
                at = datetime.fromisoformat(send.as_text(row.get("timestamp")))
            except (ValueError, RecursionError):
                continue
            if (
                row.get("subtype") == "compact_boundary"
                and row.get("sessionId") == session
                and at.tzinfo
                and at > draft.made
            ):
                return True
    return False


def _first_name(rel: str) -> str:
    """The name a side file came with, without the mark of a second version."""
    return _VERSION_MARK.sub("", rel)


class _Judge:
    """Puts every difference under a kind, or among the unexplained."""

    def __init__(
        self,
        sent: _Sent,
        behind: Mapping[str, list[str]],
        held_before: Collection[str],
        unpack: Callable[[Path], bytes] | None,
        other_homes: Collection[str],
        seen: int,
    ) -> None:
        self.sent = sent
        self.seen = seen
        self.behind_before = behind
        self.held_before = held_before
        self.unpack = unpack
        self.other_homes = other_homes
        self.counts: Counter[str] = Counter()
        self.unexplained: list[Unexplained] = []
        # file -> [the side that is behind, its hash], for the next night
        self.behind: dict[str, list[str]] = {}
        # What the server holds of the files whose absence a kind can excuse.
        self.held: set[str] = set()
        # The sessions each side holds in any folder, set once both are listed.
        self.sessions: dict[str, set[str]] = {_MAC: set(), _SERVER: set()}
        self._remembered: dict[str, set[tuple[str, str, str]]] = {_MAC: set(), _SERVER: set()}
        self._memory_apart: list[
            tuple[str, str, str, str, _File | None, _File | None]
        ] = []
        self._named_by: tuple[Sequence[_File], frozenset[str]] = ((), frozenset())
        self._followers: list[tuple[str, str, str]] = []
        self._explained: set[str] = set()

    def bad(self, name: str, file: str, why: str) -> None:
        self.unexplained.append(Unexplained(name, file, why))

    def _apart(
        self, name: str, rel: str, mac: _File | None, server: _File | None, beside: Collection[str]
    ) -> None:
        """A file that differs, or that the server lacks, named by its expected group
        when it is in one. `beside` is what the server holds there, by first names."""
        file = rel or name
        top, last = file.partition("/")[0], file.rpartition("/")[2]
        why = DIFFERS if server else SERVER_LACKS
        if (server and last in _REWRITTEN) or (beside and top in _PRECOMPACT):
            why = REWRITTEN
        elif top in archive.COMPANION_MANIFEST_KEYS and _first_name(rel) in beside:
            why = TWO_MOMENTS
        elif mac and not server and send.batch_time(mac.mtime) > self.sent.last_batch > "":
            why = AFTER_SEND
        self.bad(name, rel, why)

    def _more(self, group: str) -> None:
        self.counts[MORE] += 1
        self._explained.update((group, group.partition("/")[0]))

    def _behind(self, name: str, rel: str, side: str, sha256: str) -> bool:
        """Note which copy is behind. False when it was already, with these bytes."""
        key = f"{name}/{rel}" if rel else name
        self.behind[key] = [side, sha256]
        return self.behind_before.get(key) != [side, sha256]

    def _hold(self, rel: str) -> None:
        self.held.add(_mark(rel))

    def _lost(self, rel: str) -> bool:
        """An archive only ever grows, so a file the server had is never "not sent"."""
        return _mark(rel) in self.held_before

    # --- a session's folder

    def folder(self, name: str, mac: _Folder | None, server: _Folder | None) -> None:
        session = _after_stamp(name.partition("/")[2])
        ours = mac.files if mac else {}
        theirs = server.files if server else {}
        main = f"{session}{_JSONL}"
        self._drawn_alone(name, main, mac, server)
        if server:
            self._hold(name)
        if session in self.sessions[_SERVER if server is None else _MAC] and not (mac and server):
            self.bad(name, "", ELSEWHERE)
            return
        first_names = {_first_name(rel) for rel in theirs}
        for rel in sorted(ours.keys() | theirs.keys()):
            one, two = ours.get(rel), theirs.get(rel)
            if two and rel.partition("/")[0] in _HELD_BY_NAME:
                self._hold(f"{name}/{rel}")
            tokens = [session]
            if rel.startswith(f"{archive.SUBAGENTS_DIR}/"):
                tokens.append(_after_stamp(rel.split("/")[1]))
            if one and two and one.sha256 == two.sha256:
                self.counts[DATES] += one.mtime != two.mtime
            elif rel == ORIGIN_FILE:
                self.counts[NOTES] += 1
            elif rel in _FOLLOWERS and mac is None:
                self._followers.append((name, rel, name))
            elif one and two and self._replaced(rel, one, two, tokens):
                self.counts[REPLACED] += 1
            elif one and self._spent(name, rel, one, session, ours, theirs):
                self.counts[REPLACED if two else SPENT] += 1
            elif one and two:
                self._both(name, rel, one, two, tokens, session)
            elif two:
                self._server_only(name, rel, two, tokens, theirs, session)
            elif one:
                self._mac_only(name, rel, one, ours, session, first_names, theirs.get(main))
        if mac and server:
            self._pages(name, session, mac, server)

    def _replaced(self, rel: str, mac: _File, server: _File, tokens: Collection[str]) -> bool:
        """A file with one name that Claude Code wrote over after the Mac's sweep read it,
        proved by what the machine sent: the server has the later version."""
        last = rel.rpartition("/")[2]
        if last not in _REWRITTEN:
            return False
        from_here = _from(rel, tokens)
        return self.sent.replaced(
            mac.sha256,
            server.sha256,
            lambda sent: _written_over(sent[-1]) == last and from_here(sent),
        )

    def _spent(
        self,
        name: str,
        rel: str,
        mac: _File,
        session: str,
        ours: Mapping[str, _File],
        theirs: Mapping[str, _File],
    ) -> bool:
        """A compaction draft the Mac's sweep saw and the sender no longer found. Claude
        Code keeps one draft, and removes it once used, so it is harmless only when the
        server holds what came after it: a later draft the machine sent, or a compaction
        in the transcript that is later than the draft. And the Mac's transcript must be
        the start of the server's, or the two are not one session going on."""
        if rel.partition("/")[0] not in _PRECOMPACT:
            return False
        latest = theirs.get(archive.PRECOMPACT_FILE)
        sent = latest is not None and self.sent.held(latest.sha256, _from(rel, [session]))
        if rel in theirs:
            # The server's own draft must be one it was sent, or one the Mac has too.
            if not sent and theirs[rel].sha256 not in {one.sha256 for one in ours.values()}:
                return False
        elif self._lost(f"{name}/{rel}"):
            return False
        draft = _draft(mac, session)
        mine, whole = (side.get(f"{session}{_JSONL}") for side in (ours, theirs))
        if draft is None or mine is None or whole is None:
            return False
        if mine.sha256 != whole.sha256 and _behind(mine.path, whole.path)[0] not in ("", _MAC):
            return False
        later = _draft(latest, session) if latest and sent else None
        if later and later.made > draft.made:
            return True
        return _compacted_after(whole.path, draft, session)

    def _was_sent(self, rel: str, file: _File, tokens: Collection[str], session: str) -> bool:
        if rel == archive.PROMPTS_FILE:
            return self.sent.prompts(session, file.path.read_bytes())
        return self.sent.held(file.sha256, _from(rel, tokens))

    def _both(
        self, name: str, rel: str, mac: _File, server: _File, tokens: Collection[str], session: str
    ) -> None:
        if not _grows(rel):
            self._apart(name, rel, mac, server, (_first_name(rel),))
            return
        found = self._by_lines(mac, server)
        if isinstance(found, str):
            self.bad(name, rel, found)
            return
        kinds, behind = found
        if behind == _MAC and not self._was_sent(rel, server, tokens, session):
            self.bad(name, rel, NO_LIST)
        elif OPEN in kinds and not self._behind(
            name, rel, behind, (mac if behind == _MAC else server).sha256
        ):
            self.bad(name, rel, NOT_CLEARED)
        elif behind == _SERVER and mac.mtime <= self.seen:
            # The Mac's copy is as it was on the last night, when the server had it all.
            self.bad(name, rel, LOST)
        else:
            self.counts.update(kinds)

    @staticmethod
    def _by_lines(mac: _File, server: _File) -> tuple[tuple[str, ...], str] | str:
        """(the kinds, which side is behind), or why no kind fits."""
        behind, owners = _behind(mac.path, server.path)
        if behind == "":
            return (OWNER,), ""
        if behind:
            return ((OPEN, OWNER) if owners else (OPEN,)), behind
        if _has_every_line(server.path, mac.path):
            return (MORE,), _MAC
        return SERVER_LACKS_LINES if _has_every_line(mac.path, server.path) else BOTH_LACK

    def _server_only(
        self,
        name: str,
        rel: str,
        file: _File,
        tokens: Collection[str],
        beside: Mapping[str, _File],
        session: str,
    ) -> None:
        sent = self._was_sent(rel, file, tokens, session)
        if self._twin(name, rel, file, beside, None if sent else ()):
            return
        if sent:
            self._more(name)
        else:
            self.bad(name, rel, NO_LIST)

    def _mac_only(
        self,
        name: str,
        rel: str,
        file: _File,
        beside: Mapping[str, _File],
        session: str,
        server_has: Collection[str],
        arrived: _File | None,
    ) -> None:
        other = session in self.other_homes
        mine = beside.get(f"{session}{_JSONL}")
        plain = [one for one in (mine, arrived) if one]
        if self._lost(f"{name}/{rel}") or (other and self._lost(name)):
            self.bad(name, rel, LOST)
        elif other:
            self.counts[OTHER_HOME] += 1
        elif not self._twin(name, rel, file, beside, [arrived] if arrived else ()) and (
            not self._copy(rel, session, plain)
        ):
            self._apart(name, rel, file, None, server_has)

    def _copy(self, rel: str, session: str, archived: Sequence[_File] = ()) -> bool:
        place, _, copy = rel.partition("/")
        if place != archive.FILE_HISTORY_DIR:
            return False
        copy = _first_name(copy)
        kind = self.sent.copy_kind(session, copy)
        if kind == COPY_UNNAMED and archived:
            # A transcript that never arrived names nothing; the archived one may.
            if self._named_by[0] != archived:
                names = frozenset(send.real_names(one.path for one in archived))
                self._named_by = (archived, names)
            if copy in self._named_by[1]:
                return False
        if kind:
            self.counts[kind] += 1
        return kind is not None

    def _twin(
        self,
        name: str,
        rel: str,
        file: _File,
        beside: Mapping[str, _File],
        transcripts: Sequence[_File] | None,
    ) -> bool:
        """A packed file beside the plain one. True when this settles it, either way.
        One that holds more than its plain twin needs one of `transcripts` to hold that
        too: the server's plain copy, for a packed file of the Mac's. None asks for
        nothing more, because these bytes were sent."""
        plain = beside.get(rel.removesuffix(_ZST))
        if not rel.endswith(_ZST) or plain is None:
            return False
        self._pair(name, rel, file.path, plain.path, transcripts)
        return True

    def _pair(
        self,
        name: str,
        rel: str,
        packed: Path,
        plain: Path,
        transcripts: Sequence[_File] | None = None,
    ) -> None:
        try:
            data = self.unpack(packed) if self.unpack else None
        except Exception:  # the caller's own reader, with errors of its own
            data = None
        if data is None:
            self.bad(name, rel, PACKED_UNREAD)
            return
        # Its account-owner lines may have been taken out before it was packed.
        behind = _behind(data, plain)[0]
        if behind == _SERVER and transcripts is not None:
            fine = any(_behind(data, one.path)[0] in ("", _MAC) for one in transcripts)
        else:
            fine = behind is not None
        if fine:
            self.counts[TWIN] += 1
        else:
            self.bad(name, rel, PACKED_DIFFERS)

    # --- the machine's folder on the server

    def kept(self, place: Path) -> None:
        """Two things only the machine's folder shows: a session sent plain and later
        packed, and two copies the intake could not make one of."""
        keep = place / intake.KEEP_DIR
        for rel, path in _files_under(keep) if keep.is_dir() else ():
            plain = path.with_name(path.name.removesuffix(_ZST))
            if rel.endswith(f"{_JSONL}{_ZST}") and plain.is_file():
                self._pair(f"{intake.KEEP_DIR}/{rel}", "", path, plain)
        clashes = place / intake.CLASH_DIR
        for rel, path in _files_under(clashes) if clashes.is_dir() else ():
            if not _skipped(path.name):
                self.bad(f"{intake.CLASH_DIR}/{rel}", "", CLASH)

    def _drawn_alone(
        self, name: str, main: str, mac: _Folder | None, server: _Folder | None
    ) -> None:
        """Pages that no transcript in their own folder can have been drawn from, and
        the pages of a session only the server has."""
        for side in (mac, server):
            if side is None:
                continue
            agents = {rel.rpartition("/")[0] for rel in side.files if _grows(rel)}
            top = side.manifest is not None or any("/" not in page for page in side.pages)
            stray = {page.rpartition("/")[0] for page in side.pages if "/" in page} - agents
            if stray or (top and main not in side.files):
                self.bad(name, "pages", PAGES_DIFFER)
                return
        if server and not mac and (file := server.files.get(main)):
            drawn = frozenset(page for page in server.pages if "/" not in page)
            if server.manifest is None:
                fine = not drawn and parse_session(file.path.read_bytes()).hidden
            else:
                fine = drawn == _PAGES and server.manifest.get("source_hash") == file.sha256
            if not fine:
                self.bad(name, "pages", PAGES_DIFFER)

    def _pages(self, name: str, session: str, mac: _Folder, server: _Folder) -> None:
        """Pages are drawn from the transcript, so they are judged by what they were
        drawn from and with, never by their bytes."""
        transcript = f"{session}{_JSONL}"
        ours, theirs = mac.files.get(transcript), server.files.get(transcript)
        same = ours is not None and theirs is not None and ours.sha256 == theirs.sha256
        settings: list[object] = []
        fine = True
        for side, file in ((mac, ours), (server, theirs)):
            drawn = frozenset(page for page in side.pages if "/" not in page)
            if side.manifest is not None:
                settings.append([side.manifest.get(k) for k in ("config", "renderer_version")])
                fine = fine and drawn == _PAGES
                if file is None:
                    return  # said already, by `_drawn_alone`
                fine = fine and side.manifest.get("source_hash") == file.sha256
            elif file is not None:
                fine = fine and not drawn
                if (mac.manifest is None) != (server.manifest is None):
                    # Only one side has pages: the other must be hidden, and by lines
                    # the first one has and it has not.
                    fine = fine and not same and parse_session(file.path.read_bytes()).hidden
        if len(settings) == 2:
            fine = fine and settings[0] == settings[1]
        agents = {rel.rpartition("/")[0] for rel in mac.files.keys() & server.files.keys()}
        for page in mac.pages ^ server.pages:
            if "/" in page and page.rpartition("/")[0] in agents:
                fine = False
        if not fine:
            self.bad(name, "pages", PAGES_DIFFER)

    # --- every file outside a session's folder

    def loose(self, rel: str, mac: _File | None, server: _File | None) -> None:
        if server:
            self._hold(rel)
        if mac and server and mac.sha256 == server.sha256:
            self.counts[DATES] += mac.mtime != server.mtime
        elif rel in _NOTE_FILES or rel.startswith(_MARKERS):
            self.counts[NOTES] += 1
        elif (memory := _memory_parts(rel)) is not None:
            self._memory(rel, *memory, mac, server)
        elif server and not mac and rel.rpartition("/")[2] in _FOLLOWERS:
            self._followers.append((rel, "", rel.rpartition("/")[0]))
        elif mac and server:
            if _grows(rel):
                self._both(rel, "", mac, server, (), "")
            else:
                self._apart(rel, "", mac, server, ())
        else:
            self._one_side(rel, mac, server)

    def _one_side(self, rel: str, mac: _File | None, server: _File | None) -> None:
        parts = rel.split("/")
        # Outside a session's folder a file is named for its session or agent by the
        # folder it is in, or by its own name after a hash.
        if parts[0] == archive.ORPHAN_LABEL and len(parts) == 4:
            token = _after_stamp(parts[2])
        elif parts[1:2] == [archive.IMPORTED_DIR]:
            token = _after_stamp(parts[-1]).removesuffix(_JSONL)
        else:
            token = parts[2] if len(parts) > 3 and parts[0] == archive.NOT_SESSIONS_LABEL else ""
        if server:
            if token and self.sent.held(server.sha256, _from(rel, [token])):
                self._more(rel.rpartition("/")[0])
            else:
                self.bad(rel, "", NO_LIST)
        elif mac and self._lost(rel):
            self.bad(rel, "", LOST)
        elif mac:
            stranded = parts[1:2] == [archive.STRANDED_FILE_HISTORY_DIR] and len(parts) > 3
            copy = f"{archive.FILE_HISTORY_DIR}/{'/'.join(parts[3:])}"
            if not (stranded and self._copy(copy, token)):
                self._apart(rel, "", mac, None, ())

    def _memory(
        self, rel: str, kind: str, below: list[str], mac: _File | None, server: _File | None
    ) -> None:
        base = rel.partition(f"/{kind}/")[0]
        for side, file in ((_MAC, mac), (_SERVER, server)):
            if file:
                self._remembered[side].add((base, kind, file.sha256))
        history = kind == archive.MEMORY_HISTORY_DIR
        # A version is kept as <file>/<hash><ending>.
        wanted = _memory_path(below[:-1] if history else below)
        if mac and server:
            # Many projects have a file of this name. If the Mac's bytes are the last
            # that were sent, the server is the one that is behind; and so it is when
            # nothing was sent since the Mac's sweep read a version it never sent.
            fine = (
                not history
                and self.sent.newest_memory(server.sha256, wanted, self.sent.tonight)
                and not self.sent.newest_memory(mac.sha256, wanted)
            )
            why = DIFFERS
        elif server:
            fine, why = self.sent.held(server.sha256, wanted), NO_LIST
        else:
            # The latest copy is judged by its own name, so a version is an older one.
            fine, why = history, SERVER_LACKS
            if history and self._lost(rel):
                fine, why = False, LOST
        if not fine:
            # Where it went is known once all of the memory was seen.
            self._memory_apart.append((rel, why, base, kind, mac, server))
        elif server and not mac and not history:
            self._more(rel.rpartition("/")[0])
        else:
            self.counts[MEMORY] += 1

    # --- the dated copies of the prompt history

    def snapshots(self, mac: Mapping[str, _File], server: Mapping[str, _File]) -> None:
        """Each copy is the whole prompt history on one day, so each starts the next. The
        newest on each side must be on the other, or start or be started by one there;
        the older ones may be any days."""
        for rel in server:
            self._hold(rel)
        for rel in mac.keys() - server.keys():
            if self._lost(rel):
                self.bad(rel, "", LOST)
        ours = {one.sha256: one for one in mac.values()}
        theirs = {one.sha256: one for one in server.values()}
        apart = ours.keys() ^ theirs.keys()
        if not apart:
            return
        after = _started_by({**ours, **theirs})
        # The newest copy of a side that is behind; the other side may hold it too.
        stale: set[tuple[str, str]] = set()
        for side, here, there in ((_MAC, ours, theirs), (_SERVER, theirs, ours)):
            newest_there = {sha for sha in there if not after[sha] & there.keys()}
            for sha in sorted(here.keys() - there.keys()):
                rel = f"{_SNAPSHOTS}{here[sha].path.name}"
                if after[sha] & here.keys():
                    self.counts[NOTES] += 1  # an older one
                    continue
                newer_there = after[sha] & there.keys()
                older_there = {old for old in newest_there if sha in after[old]}
                if side == _SERVER and not self.sent.held(
                    sha, lambda sent: sent == [send.HISTORY_FILE]
                ):
                    self.bad(rel, "", NO_LIST)
                elif newer_there or older_there:
                    self.counts[NOTES] += 1
                    stale |= {(side, sha)} if newer_there else set()
                    stale |= {(_SERVER if side == _MAC else _MAC, old) for old in older_there}
                else:
                    self.bad(rel, "", SERVER_LACKS_LINES if side == _MAC else BOTH_LACK)

        for side, sha in sorted(stale):
            rel = f"{_SNAPSHOTS}{(ours if side == _MAC else theirs)[sha].path.name}"
            if not self._behind(f"{_SNAPSHOTS}{side}", sha, side, sha):
                self.bad(rel, "", NOT_CLEARED)

    # --- the end

    def finish(self) -> None:
        """What could only be said once everything was seen. A note ccw made beside
        other files is explained when they are."""
        for rel, why, base, kind, mac, server in self._memory_apart:
            moved = (
                not mac or (base, kind, mac.sha256) in self._remembered[_SERVER]
            ) and (not server or (base, kind, server.sha256) in self._remembered[_MAC])
            self.bad(rel, "", why if why == LOST or not moved else SHARED_MEMORY)
        worse = {one.name for one in self.unexplained}
        worse |= {name.rpartition("/")[0] for name in worse}
        worse |= {name.partition("/")[0] for name in worse}
        for name, rel, group in self._followers:
            if group in self._explained and group not in worse:
                self._more(group)
            else:
                self.bad(name, rel, NO_LIST)


def _mark(rel: str) -> str:
    """A path as 16 characters: there are over 100,000 to remember."""
    return store.sha256_hex(os.fsencode(rel))[:16]


def _started_by(files: Mapping[str, _File]) -> dict[str, set[str]]:
    """For each file, the others it is an exact start of. Each file is read once."""
    by_size: dict[int, list[str]] = {}
    for sha, one in files.items():
        by_size.setdefault(one.size, []).append(sha)
    after: dict[str, set[str]] = {sha: set() for sha in files}
    for sha, one in files.items():
        for size, digest in _digests_at(one.path, sorted(n for n in by_size if n < one.size)):
            if digest in by_size[size]:
                after[digest].add(sha)
    return after


def _digests_at(path: Path, sizes: Sequence[int]) -> Iterator[tuple[int, str]]:
    """The hash of a file's first n bytes, for each n in order."""
    digest = hashlib.sha256()
    at = 0
    waiting = list(sizes)
    for block in store.file_blocks(path):
        start = 0
        while waiting and waiting[0] <= at + len(block):
            size = waiting.pop(0)
            digest.update(block[start : size - at])
            start = size - at
            yield size, digest.copy().hexdigest()
        if not waiting:
            return
        digest.update(block[start:])
        at += len(block)


# --- what happened around the compare --------------------------------------------------


@dataclass(frozen=True)
class _Beat:
    """What a sweep wrote when it ended."""

    version: str
    started: datetime
    ended: datetime
    failed: int
    unfiled: int


def _beat(root: Path) -> _Beat:
    row = send.as_row(json.loads((root / archive.HEARTBEAT_REMOTE).read_bytes()))
    started = datetime.fromisoformat(send.as_text(row.get("started_at")))
    ended = datetime.fromisoformat(send.as_text(row.get("at")))
    if started.tzinfo is None or ended.tzinfo is None or started > ended:
        raise ValueError("its times are not usable")
    return _Beat(
        send.as_text(row.get("ccw_version")),
        started,
        ended,
        send.as_number(row.get("failed")),
        send.as_number(row.get("unfiled", -1)),
    )


def _around(
    mac: _Beat, server: _Beat, receipts: Mapping[str, dict[str, object]], sent: _Sent
) -> Iterator[NotClean]:
    for side, beat in ((_MAC, mac), (_SERVER, server)):
        if beat.failed:
            yield NotClean(SWEEP_FAILED, f"{side}: {beat.failed}")
    if server.started < mac.ended:
        yield NotClean(SWEEP_ORDER)
    if mac.version != server.version:
        yield NotClean(TWO_VERSIONS)
    # Made after the Mac's sweep ended, and taken in before the server's began.
    first = send.batch_time(mac.ended.timestamp())
    between = {
        batch: row
        for batch, row in receipts.items()
        if batch >= first
        and datetime.fromisoformat(send.as_text(row.get("made"))) <= server.started
    }
    if not between:
        yield NotClean(NO_RECEIPT)
    elif not sent.whole_send(mac.ended, between):
        yield NotClean(SEND_PART)
    refused = [
        batch
        for batch, row in between.items()
        if row.get("ok") is not True
        # A file that changed on its way is refused, and the next send brings it.
        and (
            row.get("error")
            or not all(sent.came_later(path, batch, between) for path in _not_held(row))
        )
    ]
    if refused:
        yield NotClean(SEND_FAILED, ", ".join(sorted(refused)))


# --- the count of nights ---------------------------------------------------------------


@dataclass
class _Saved:
    nights: dict[str, dict[str, object]] = field(default_factory=dict[str, dict[str, object]])
    last: str = ""
    behind: dict[str, list[str]] = field(default_factory=dict[str, list[str]])
    behind_before: dict[str, list[str]] = field(default_factory=dict[str, list[str]])
    held: set[str] = field(default_factory=set[str])
    # The end of the last night's server sweep: a file older than that was compared.
    seen: int = 0
    seen_before: int = 0

    def in_a_row(self, day: date) -> int:
        """Clean nights up to and with this one. A night that is not here breaks it:
        that is what a compare that never ran, or was cut, leaves behind."""
        count = 0
        while self.nights.get(day.isoformat(), {}).get("clean") is True:
            count += 1
            day -= timedelta(days=1)
        return count


def _pairs(value: object) -> dict[str, list[str]]:
    return {k: [send.as_text(x) for x in send.as_rows(v)] for k, v in send.as_row(value).items()}


def _load(state: Path) -> _Saved:
    """The saved nights; none before the first. Raises ValueError for a damaged file."""
    try:
        row = send.as_row(json.loads((state / STATE_FILE).read_bytes()))
    except FileNotFoundError:
        return _Saved()
    if row.get("format") != _FORMAT:
        raise ValueError("another format")
    return _Saved(
            {day: send.as_row(one) for day, one in send.as_row(row.get("nights")).items()},
            send.as_text(row.get("last")),
            _pairs(row.get("behind")),
            _pairs(row.get("behind_before")),
            set(send.as_text(row.get("held")).split()),
            send.as_number(row.get("seen")),
            send.as_number(row.get("seen_before")),
        )


def _save(state: Path, saved: _Saved) -> None:
    row = {
        "format": _FORMAT,
        "nights": dict(sorted(saved.nights.items())[-_KEEP_NIGHTS:]),
        "last": saved.last,
        "behind": saved.behind,
        "behind_before": saved.behind_before,
        "held": " ".join(sorted(saved.held)),
        "seen": saved.seen,
        "seen_before": saved.seen_before,
    }
    state.mkdir(parents=True, exist_ok=True)
    store.atomic_write(state / STATE_FILE, json.dumps(row, indent=1).encode("ascii"))


def _overlap(one: Path, two: Path) -> bool:
    one, two = one.resolve(), two.resolve()
    return one == two or one in two.parents or two in one.parents


# --- one night -------------------------------------------------------------------------


def night(
    mac: Path,
    server: Path,
    place: Path,
    state: Path,
    *,
    zone: str,
    unpack: Callable[[Path], bytes] | None = None,
    other_homes: Collection[str] = (),
) -> Night:
    """Compare the archive at `mac` with the one at `server`, and count the night.

    `place` is the machine's folder that `intake.take` works in, `state` a folder of
    this module's own. `unpack` gives the bytes of a `.zst` file, which Python 3.13
    cannot; without it such a file is unexplained. `other_homes` are the sessions
    known to come from a Claude home that is not sent.

    Raises ValueError when the folders overlap (an archive compared with itself is
    always the same) or when a later night was counted already."""
    folders = (mac, server, place, state)
    if any(_overlap(one, two) for at, one in enumerate(folders) for two in folders[at + 1 :]):
        raise ValueError("the two archives, the machine's folder and the state overlap")
    reasons: list[NotClean] = []
    for side, root in ((_MAC, mac), (_SERVER, server)):
        problem = archive.root_problem(root, zone, warehouse_root=None)
        if problem:
            reasons.append(NotClean(NO_ARCHIVE, f"{side}: {problem}"))
    beats: list[_Beat] = []
    for side, root in ((_MAC, mac), (_SERVER, server)) if not reasons else ():
        try:
            beats.append(_beat(root))
        except (OSError, ValueError, KeyError, RecursionError) as exc:
            reasons.append(NotClean(NO_HEARTBEAT, f"{side}: {exc}"))
    if len(beats) != 2:
        # Nothing is counted: the night is missing, and that breaks the row.
        return Night(None, 0, ("", ""), 0, {}, 0, (-1, -1), (), tuple(reasons))
    ours, theirs = beats
    day = ours.started.astimezone(ZoneInfo(zone)).date()
    if ours.ended.astimezone(ZoneInfo(zone)) >= datetime(
        day.year, day.month, day.day, _LAST_HOUR, tzinfo=ZoneInfo(zone)
    ):
        reasons.append(NotClean(SWEEP_LATE))
    try:
        saved = _load(state)
    except (OSError, ValueError, RecursionError) as exc:
        # What the server ever held was in there, so tonight cannot tell a loss.
        reasons.append(NotClean(NO_MEMORY, str(exc)))
        saved = _Saved()
    if saved.last > day.isoformat():
        raise ValueError(f"a later night, {saved.last}, was counted already")
    again = saved.last == day.isoformat()
    before = saved.behind_before if again else saved.behind
    seen = saved.seen_before if again else saved.seen

    def unread(where: str, exc: Exception) -> None:
        reasons.append(NotClean(UNREAD, f"{where}: {type(exc).__name__}: {exc}"))

    try:
        receipts = _receipts(place)
        sent = _Sent(place, receipts, send.batch_time(ours.started.timestamp()))
        reasons.extend(_around(ours, theirs, receipts, sent))
    except (OSError, ValueError, KeyError, RecursionError) as exc:
        unread("what the machine sent", exc)
        sent = _Sent(state / "nothing", {})
    judge = _Judge(sent, before, saved.held, unpack, other_homes, seen)
    sessions, left_out = _compare(mac, server, judge, unread)
    try:
        judge.kept(place)
    except (OSError, RecursionError) as exc:
        unread("the machine's folder", exc)
    try:
        if [_beat(mac), _beat(server)] != beats:
            reasons.append(NotClean(MOVED))
    except (OSError, ValueError, KeyError, RecursionError):
        reasons.append(NotClean(MOVED))
    if not sessions and not any(one.why == UNREAD for one in reasons):
        reasons.append(NotClean(NO_ARCHIVE, "no session in either"))
    if judge.unexplained:
        reasons.append(NotClean(UNEXPLAINED))
    versions = (ours.version, theirs.version)
    yesterday = saved.nights.get((day - timedelta(days=1)).isoformat(), {})
    if yesterday.get("clean") is True and yesterday.get("versions") != list(versions):
        reasons.append(NotClean(NEW_VERSION))
    if saved.nights.get(day.isoformat(), {}).get("clean") is False and not reasons:
        reasons.append(NotClean(ALREADY_NOT))

    counts = {kind: judge.counts[kind] for kind in KINDS}
    saved.nights[day.isoformat()] = {
        "clean": not reasons,
        "versions": list(versions),
        "sessions": sessions,
        "counts": counts,
        "unexplained": len(judge.unexplained),
        "not_clean": list(dict.fromkeys(one.why for one in reasons)),
    }
    saved.last = day.isoformat()
    saved.behind_before = dict(before)
    # A file in a folder that was not read is still as far behind as it was.
    unfinished = any(one.why == UNREAD for one in reasons)
    saved.seen_before = seen
    saved.seen = seen if unfinished else int(theirs.ended.timestamp())
    saved.behind = {**before, **judge.behind} if unfinished else judge.behind
    # Never taken out again: a file the server lost stays unexplained until it is back.
    saved.held |= judge.held
    _save(state, saved)
    return Night(
        day,
        saved.in_a_row(day),
        versions,
        sessions,
        counts,
        left_out,
        (ours.unfiled, theirs.unfiled),
        tuple(judge.unexplained),
        tuple(reasons),
    )


def _compare(
    mac: Path, server: Path, judge: _Judge, unread: Callable[[str, Exception], None]
) -> tuple[int, int]:
    """Judge every file of both archives. Returns the session folders compared, and
    the files left out on both sides."""
    ours, theirs = _tree(mac, unread), _tree(server, unread)
    left_out = ours.left_out + theirs.left_out
    names = ours.folders.keys() | theirs.folders.keys()
    for side, tree in ((_MAC, ours), (_SERVER, theirs)):
        judge.sessions[side] = {_after_stamp(name.partition("/")[2]) for name in tree.folders}
    compared = 0

    def both_folders(name: str) -> tuple[_Folder | None, _Folder | None]:
        return _read_folder(ours.folders.get(name)), _read_folder(theirs.folders.get(name))

    for name, (one, two) in _read_both(names, both_folders, unread):
        compared += 1
        left_out += sum(side.left_out for side in (one, two) if side)
        try:
            judge.folder(name, one, two)
        except (OSError, ValueError, RecursionError) as exc:
            unread(name, exc)

    def both_files(rel: str) -> tuple[_File | None, _File | None]:
        one, two = ours.loose.get(rel), theirs.loose.get(rel)
        return _hashed(one) if one else None, _hashed(two) if two else None

    snapshots: tuple[dict[str, _File], dict[str, _File]] = ({}, {})
    for rel, pair in _read_both(ours.loose.keys() | theirs.loose.keys(), both_files, unread):
        try:
            if rel.startswith(_SNAPSHOTS):
                for side, one in zip(snapshots, pair, strict=True):
                    if one:
                        side[rel] = one
            else:
                judge.loose(rel, *pair)
        except (OSError, ValueError, RecursionError) as exc:
            unread(rel, exc)
    try:
        judge.snapshots(*snapshots)
    except OSError as exc:
        unread(_SNAPSHOTS, exc)
    judge.finish()
    return compared, left_out
