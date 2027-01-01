"""Send a machine's Claude files to the server's drop folder (#11540, stage 2).

One send lists what is new, copies it as one or more batches, and writes each
batch's list last: a batch with no list is not finished, so nobody uses it. A
batch counts as taken only when the server's receipt says so (`intake.py`).

The machine's own note (`sent.json`) says what a receipt confirmed, so a daily
send can leave it out. It holds nothing that matters: without it everything is
sent again, and a full send reads and hashes every file whatever the note says.

READ-ONLY toward the source, always. How the files travel is a `Drop`: a plain folder
(`Folder`, here) or the server over the network (`transport.Server`).
"""

import errno
import fnmatch
import hashlib
import json
import os
import secrets
import stat
import time
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol, cast

from cc_warehouse import archive, external, store

# --- what is sent: the one list, asked by the sender and again by the intake -----------

HISTORY_FILE = "history.jsonl"
PASTE_DIR = "paste-cache"
MEMORY_DIR = "memory"
PROJECTS_DIR = "projects"
PLACES = (PROJECTS_DIR, external.FILE_HISTORY_DIR, PASTE_DIR, external.TODOS_DIR)

# A second lock, by file name in any case, inside the 5 places.
REFUSED_NAMES = (
    ".credentials.json",
    "credentials*.json",
    "auth.json",
    "*.pem",
    "*.key",
    "*.p12",
    "id_rsa*",
    "id_ed25519*",
    "id_ecdsa*",
    ".netrc",
    ".env",
    ".env.*",
)

# Folders of a Claude home known not to be sent. Any other new one is named, once.
NEVER_SENT = frozenset(
    {
        "ssh",
        "sessions",
        "session-env",
        "shell-snapshots",
        "plugins",
        "hooks",
        "tools",
        "logs",
        "debug",
        "chrome",
        "state",
        "uploads",
        "backups",
    }
)

BAD_PATH = "not a path that can be sent"
NOT_A_PLACE = "not in one of the 5 places"
REFUSED_NAME = "refused by its name"
LINK = "a link, never followed"
NOT_A_FILE = "not a plain file"
UNREADABLE = "could not be read"
GONE = "gone before it was copied"
LONG_NAME = "its name is too long to copy"
# Copies Claude kept of files it changed (file-history/), counted and not named: most
# belong to packed sessions, and a name for each would swamp the list.
REFUSED_REAL_NAME = "refused real name"
UNNAMED = "no transcript names it"
PACKED = "transcript is packed"


def login_name(name: str) -> bool:
    """True for a file name that is a login, a key or a password file."""
    return any(fnmatch.fnmatchcase(name.lower(), pattern) for pattern in REFUSED_NAMES)


def refusal(path: str) -> str | None:
    """Why `<home>/<place>/...` may not be sent, or None when it may."""
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts) or any(
        unicodedata.category(char) == "Cc" for char in path
    ):
        return BAD_PATH
    rest = parts[1:]
    if rest != [HISTORY_FILE] and (len(rest) < 2 or rest[0] not in PLACES):
        return NOT_A_PLACE
    if rest[0] == PASTE_DIR and len(rest) != 2:
        return NOT_A_PLACE
    return REFUSED_NAME if login_name(parts[-1]) else None


def inside(root: Path, path: str) -> bool:
    """True when no part of `path` under `root` is a link."""
    real = os.path.join(os.path.realpath(root), *path.split("/"))
    return os.path.realpath(root / path) == real


# --- the shapes ------------------------------------------------------------------------

FORMAT = 1
FILES_DIR = "files"
LIST_FILE = "list.json"
NOTE_FILE = "sent.json"
LOCK = "send"

MAX_BATCH_BYTES = 5 * 10**9
MAX_BATCH_FILES = 50_000
# A batch with no receipt for this long is given up, and its files sent again.
WAITING_LIMIT = 36 * 3600.0


# Why a file that was sent is not held, when no receipt says it.
UNUSABLE = "its list could not be used"
NO_ANSWER = "no receipt came"


class Busy(Exception):
    """Another run of the same kind holds the lock."""


class CutShort(Exception):
    """`go_on` said no before a batch. The batches before it stand."""


@dataclass(frozen=True)
class Home:
    """A Claude home, and the plain name it has on the server."""

    name: str
    path: Path

    def __post_init__(self) -> None:
        if "/" in self.name or refusal(f"{self.name}/{HISTORY_FILE}"):
            raise ValueError(f"not a plain name for a home: {self.name!r}")


@dataclass(frozen=True)
class Listed:
    path: str
    size: int
    sha256: str
    mtime_ns: int


@dataclass(frozen=True)
class NotSent:
    """One file, or `count` files under one folder."""

    path: str
    why: str
    count: int = 1


@dataclass(frozen=True)
class BatchList:
    batch: str
    made: str
    full: bool
    files: tuple[Listed, ...]
    not_sent: tuple[NotSent, ...] = ()
    unknown: tuple[str, ...] = ()
    # When its send began, and which batch of how many this one is.
    began: str = ""
    number: int = 1
    of: int = 1

    def to_bytes(self) -> bytes:
        return json.dumps({"format": FORMAT, **asdict(self)}, indent=1).encode("ascii")


@dataclass(frozen=True)
class Sent:
    """What one send did. `not_sent` is everything it saw and left, with why."""

    batches: tuple[str, ...]
    listed: int
    copied: int
    not_sent: tuple[NotSent, ...]
    unknown: tuple[str, ...]


def as_row(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("not a JSON object")
    return cast(dict[str, object], value)


def as_rows(value: object) -> list[object]:
    if not isinstance(value, list):
        raise ValueError("not a JSON list")
    return cast(list[object], value)


def as_text(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("not a text")
    return value


def as_number(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError("not a whole number")
    return value


def _listed(value: object) -> Listed:
    row = as_row(value)
    found = Listed(
        as_text(row.get("path")),
        as_number(row.get("size")),
        as_text(row.get("sha256")),
        as_number(row.get("mtime_ns")),
    )
    if found.size < 0 or not store.is_sha256_hex(found.sha256):
        raise ValueError(f"not a size and a sha256: {found.path!r}")
    return found


def _not_sent(value: object) -> NotSent:
    row = as_row(value)
    return NotSent(as_text(row.get("path")), as_text(row.get("why")), as_number(row.get("count")))


def read_list(data: bytes) -> BatchList:
    """A batch's list, or ValueError when it is not one, whole."""
    try:
        row = as_row(json.loads(data))
    except RecursionError as exc:
        raise ValueError("nested too deep") from exc
    if row.get("format") != FORMAT:
        raise ValueError(f"not a list of format {FORMAT}")
    return BatchList(
        batch=as_text(row.get("batch")),
        made=as_text(row.get("made")),
        full=row.get("full") is True,
        files=tuple(_listed(one) for one in as_rows(row.get("files"))),
        not_sent=tuple(_not_sent(one) for one in as_rows(row.get("not_sent"))),
        unknown=tuple(as_text(one) for one in as_rows(row.get("unknown"))),
        began=as_text(row.get("began", "")),
        number=as_number(row.get("number", 1)),
        of=as_number(row.get("of", 1)),
    )


# --- the machine's note ----------------------------------------------------------------


@dataclass
class _Waiting:
    list_sha256: str
    made: float
    files: dict[str, Listed]


@dataclass
class _Note:
    confirmed: dict[str, Listed] = field(default_factory=dict[str, Listed])
    waiting: dict[str, _Waiting] = field(default_factory=dict[str, _Waiting])
    told: set[str] = field(default_factory=set[str])
    # Sent, and not held as far as anyone knows: path and why. Kept until the server
    # holds the file or a person was told, because by then it may be gone from here.
    missing: dict[str, str] = field(default_factory=dict[str, str])

    def lose(self, files: Iterable[Listed], why: str) -> None:
        """A batch with no answer to go by: only its files not held before are missing."""
        for one in files:
            held = self.confirmed.get(one.path)
            if held is None or held.sha256 != one.sha256:
                self.missing[one.path] = why

    def known(self, path: str) -> Listed | None:
        """The newest copy of this file that was sent and not refused since."""
        for batch in sorted(self.waiting, reverse=True):
            if path in self.waiting[batch].files:
                return self.waiting[batch].files[path]
        return self.confirmed.get(path)


def _by_path(rows: Iterable[object]) -> dict[str, Listed]:
    return {one.path: one for one in map(_listed, rows)}


def _load_note(note_root: Path) -> _Note:
    """The note, or an empty one when it is missing or damaged: that sends again."""
    try:
        row = as_row(json.loads((note_root / NOTE_FILE).read_bytes()))
        waiting: dict[str, _Waiting] = {}
        for batch, value in as_row(row.get("waiting")).items():
            one = as_row(value)
            waiting[batch] = _Waiting(
                as_text(one.get("list_sha256")),
                float(as_number(one.get("made"))),
                _by_path(as_rows(one.get("files"))),
            )
        return _Note(
            _by_path(as_rows(row.get("confirmed"))),
            waiting,
            {as_text(name) for name in as_rows(row.get("told"))},
            {path: as_text(why) for path, why in as_row(row.get("missing", {})).items()},
        )
    except (OSError, ValueError, RecursionError):
        return _Note()


def _save_note(note_root: Path, note: _Note) -> None:
    # Written whole each time: about 20 MB for 130,000 files. If that is ever felt
    # at a session's end, keep one file per batch and fold them in on a full send.
    row = {
        "confirmed": [asdict(one) for one in note.confirmed.values()],
        "waiting": {
            batch: {
                "list_sha256": one.list_sha256,
                "made": int(one.made),
                "files": [asdict(file) for file in one.files.values()],
            }
            for batch, one in note.waiting.items()
        },
        "told": sorted(note.told),
        "missing": note.missing,
    }
    store.atomic_write(note_root / NOTE_FILE, json.dumps(row).encode("ascii"))


def waiting(note_root: Path) -> dict[str, str]:
    """The batches that were sent and have no receipt yet: name, sha256 of the list."""
    return {name: one.list_sha256 for name, one in _load_note(note_root).waiting.items()}


def _settle(note: _Note, receipt: bytes | None) -> None:
    """Move what the server says it holds from waiting to confirmed, and give up on
    a batch it has said nothing about for too long. Anything it does not hold is
    forgotten, so the next send brings it."""
    try:
        rows = as_rows(as_row(json.loads(receipt or b"")).get("receipts"))
        receipts = [as_row(one) for one in rows]
    except (ValueError, RecursionError):
        receipts = []
    for row in sorted(receipts, key=lambda one: str(one.get("batch"))):
        sent = note.waiting.pop(str(row.get("batch")), None)
        if sent is None:
            continue
        # Only a yes about exactly the list that was sent is a yes.
        if row.get("error") or row.get("list_sha256") != sent.list_sha256:
            note.lose(sent.files.values(), UNUSABLE)
            continue
        try:
            not_held = {
                as_text(one.get("path")): str(one.get("state"))
                for one in map(as_row, as_rows(row.get("files")))
                if one.get("held") is not True
            }
        except ValueError:
            note.lose(sent.files.values(), UNUSABLE)
            continue
        note.confirmed.update(sent.files)
        for path in sent.files:
            note.missing.pop(path, None)
        for path, why in not_held.items():
            note.confirmed.pop(path, None)
            note.missing[path] = why
    for batch, sent in list(note.waiting.items()):
        if abs(now() - sent.made) >= WAITING_LIMIT:
            del note.waiting[batch]
            note.lose(sent.files.values(), NO_ANSWER)


def missing(note_root: Path) -> dict[str, str]:
    """Each file that was sent and is not held, with why, that nobody was told of yet."""
    return _load_note(note_root).missing


@dataclass(frozen=True)
class SessionFile:
    """One session's own file on this machine, and what the server said it holds of it."""

    path: str
    modified: float
    # The later of its date and the moment anything about it last changed.
    touched: float
    # The server holds it as it is now, by size and date. Never proof, like `_unchanged`.
    held: bool
    # The server holds some version of it.
    known: bool


def sessions(homes: Sequence[Home], note_root: Path) -> tuple[bool, list[SessionFile]]:
    """Whether the note says anything (False when it is lost), and every session of these
    homes. From the note and the files' dates alone: no session is read, so `ccw doctor`
    can ask at each start. One counts as held in whichever project folder it was sent
    from, because a renamed folder loses nothing."""
    note = _load_note(note_root)
    found_all: list[SessionFile] = []
    confirmed: dict[str, list[Listed]] = {}
    for path, one in note.confirmed.items():
        if path.endswith(".jsonl"):
            confirmed.setdefault(path.rpartition("/")[2], []).append(one)
    for home in homes:
        for path in sorted((home.path / PROJECTS_DIR).glob("*/*.jsonl")):
            try:
                found = path.stat()
            except OSError:
                continue  # gone since, or a link to nothing
            copies = confirmed.get(path.name, [])
            found_all.append(
                SessionFile(
                    f"{home.name}/{path.relative_to(home.path).as_posix()}",
                    found.st_mtime,
                    max(found.st_mtime, found.st_ctime),
                    any(_unchanged(found, one) for one in copies),
                    bool(copies),
                )
            )
    return bool(note.confirmed), found_all


def settle(note_root: Path, receipt: bytes | None, told: Iterable[str] = ()) -> None:
    """Take a receipt into the note now, so the next send does not hear it as news, and
    drop the missing files a person was `told` of. A send that is running does the
    first itself, and to tell twice harms nothing."""
    if not store.acquire_lock(note_root, LOCK):
        return
    try:
        note = _load_note(note_root)
        _settle(note, receipt)
        for path in told:
            note.missing.pop(path, None)
        _save_note(note_root, note)
    finally:
        store.release_lock(note_root, LOCK)


# --- 1. list ---------------------------------------------------------------------------


def _walk(home: Home, rel: str, not_sent: list[NotSent]) -> Iterator[str]:
    """Every plain file under `rel`, as a path inside the home."""
    try:
        with os.scandir(home.path / rel) as found:
            entries = sorted(found, key=lambda entry: entry.name)
    except OSError:
        not_sent.append(NotSent(f"{home.name}/{rel}", UNREADABLE))
        return
    for entry in entries:
        path = f"{rel}/{entry.name}"
        try:
            if entry.is_symlink():
                not_sent.append(NotSent(f"{home.name}/{path}", LINK))
            elif entry.is_dir(follow_symlinks=False):
                yield from _walk(home, path, not_sent)
            elif entry.is_file(follow_symlinks=False):
                yield path
            else:
                not_sent.append(NotSent(f"{home.name}/{path}", NOT_A_FILE))
        except OSError:
            not_sent.append(NotSent(f"{home.name}/{path}", UNREADABLE))


def _pastes_named(home: Home, not_sent: list[NotSent]) -> frozenset[str]:
    """The paste-cache files this home's history points at, as the archive takes."""
    history = home.path / HISTORY_FILE
    if history.is_symlink() or not history.exists():
        return frozenset()
    try:
        named = archive.paste_hashes_by_session(history.read_bytes())
    except (OSError, RecursionError):
        not_sent.append(NotSent(f"{home.name}/{PASTE_DIR}", UNREADABLE))
        return frozenset()
    return frozenset(f"{PASTE_DIR}/{one}.txt" for hashes in named.values() for one in hashes)


class Copies:
    """Which file-history copies of a home may be sent (the security round of
    2026-12-26). A copy's own name says nothing, so it goes only when its session's
    plain transcript names it, and the file it is a copy of is not a login file.

    A session's transcript is read when a copy of it is asked about, so a copy that
    is left out has it read again on each send. Few should be, once packed sessions
    are out; if it is ever felt, remember the answer in the note."""

    def __init__(self, home: Home) -> None:
        self.home = home
        self.left: Counter[str] = Counter()
        self._real: dict[str, dict[str, set[str]]] = {}
        self._plain: dict[str, list[Path]] = {}
        self.packed: set[str] = set()
        for folder in self._entries(home.path / PROJECTS_DIR):
            if not folder.is_dir(follow_symlinks=False):
                continue
            for entry in self._entries(Path(folder.path)):
                if entry.is_symlink():
                    continue
                session, dot, end = entry.name.partition(".")
                if dot and end == "jsonl":
                    self._plain.setdefault(session, []).append(Path(entry.path))
                elif dot and end == "jsonl.zst":
                    self.packed.add(session)

    @staticmethod
    def _entries(folder: Path) -> list[os.DirEntry[str]]:
        try:
            with os.scandir(folder) as found:
                return list(found)
        except OSError:
            return []  # the walk over the same folder names it

    def allows(self, rel: str) -> bool:
        why = self.why(rel)
        if why:
            self.left[why] += 1
        return why is None

    def why(self, rel: str) -> str | None:
        _, session, *name = rel.split("/")
        plain = self._plain.get(session)
        if plain is None:
            return PACKED if session in self.packed else UNNAMED
        if session not in self._real:
            try:
                self._real[session] = real_names(plain)
            except OSError:
                return UNREADABLE
        real = self._real[session].get("/".join(name))
        if not real:
            return UNNAMED
        return REFUSED_REAL_NAME if any(map(login_name, real)) else None

    def not_sent(self) -> list[NotSent]:
        where = f"{self.home.name}/{external.FILE_HISTORY_DIR}"
        return [NotSent(where, why, count) for why, count in sorted(self.left.items())]


def real_names(transcripts: Iterable[Path]) -> dict[str, set[str]]:
    """Each kept copy's name, and the names of the files it is a copy of. Two line
    shapes name copies, and either alone misses many."""
    found: dict[str, set[str]] = {}

    def add(real: object, backup: object) -> None:
        if isinstance(real, str) and isinstance(backup, dict):
            copy = cast(dict[str, object], backup).get("backupFileName")
            if isinstance(copy, str) and copy:
                found.setdefault(copy, set()).add(real.replace("\\", "/").rpartition("/")[2])

    for path in transcripts:
        with path.open("rb") as lines:
            for raw in lines:
                if b"file-history-" not in raw:
                    continue
                try:
                    row = as_row(json.loads(raw))
                except (ValueError, RecursionError):
                    continue  # a line still being written: its copy goes next time
                if row.get("type") == "file-history-delta":
                    add(row.get("trackingPath"), row.get("backup"))
                elif row.get("type") == "file-history-snapshot":
                    snapshot = row.get("snapshot")
                    if isinstance(snapshot, dict):
                        tracked = cast(dict[str, object], snapshot).get("trackedFileBackups")
                        if isinstance(tracked, dict):
                            for real, backup in cast(dict[str, object], tracked).items():
                                add(real, backup)
    return found


def _candidates(home: Home, not_sent: list[NotSent]) -> Iterator[str]:
    """Every file of a home that may be sent; each one that may not is named."""
    pastes = _pastes_named(home, not_sent)
    for place in (*PLACES, HISTORY_FILE):
        top = home.path / place
        if top.is_symlink():
            not_sent.append(NotSent(f"{home.name}/{place}", LINK))
            continue
        if not os.path.lexists(top):
            continue
        for rel in [place] if place == HISTORY_FILE else _walk(home, place, not_sent):
            if place == PASTE_DIR and rel not in pastes:
                continue
            why = refusal(f"{home.name}/{rel}")
            if why:
                not_sent.append(NotSent(f"{home.name}/{rel}", why))
            else:
                yield rel


def _unchanged(found: os.stat_result, known: Listed | None) -> bool:
    """A daily send's shortcut: this file still has the size and date of the copy
    that was sent, so it is not read again. Never proof (R1): a full send does not
    ask, and neither does the server (DESIGN 15, 2026-12-26)."""
    return (
        known is not None
        and found.st_size == known.size
        and found.st_mtime_ns == known.mtime_ns
    )


def _read(path: Path, listed_as: str, found: os.stat_result) -> Listed:
    """Size and hash of the bytes there were when it was looked at; a live session
    may have grown since, and the rest comes with the next send."""
    digest = hashlib.sha256()
    size = 0
    for block in store.file_blocks(path, found.st_size):
        digest.update(block)
        size += len(block)
    return Listed(listed_as, size, digest.hexdigest(), found.st_mtime_ns)


def _list_home(home: Home, note: _Note, full: bool, not_sent: list[NotSent]) -> Iterator[Listed]:
    if not home.path.is_dir() or not os.access(home.path, os.R_OK | os.X_OK):
        not_sent.append(NotSent(home.name, UNREADABLE))
        return
    copies = Copies(home)
    for rel in _candidates(home, not_sent):
        name = f"{home.name}/{rel}"
        path = home.path / rel
        try:
            found = path.lstat()
            if not stat.S_ISREG(found.st_mode):
                not_sent.append(NotSent(name, NOT_A_FILE))
            elif not full and _unchanged(found, note.known(name)):
                continue
            elif not rel.startswith(f"{external.FILE_HISTORY_DIR}/") or copies.allows(rel):
                yield _read(path, name, found)
        except FileNotFoundError:
            not_sent.append(NotSent(name, GONE))
        except OSError:
            not_sent.append(NotSent(name, UNREADABLE))
    not_sent.extend(copies.not_sent())


def _unknown(home: Home) -> Iterator[str]:
    try:
        with os.scandir(home.path) as found:
            names = sorted(entry.name for entry in found if entry.is_dir())
    except OSError:
        return
    for name in names:
        if name not in PLACES and name not in NEVER_SENT:
            yield f"{home.name}/{name}"


# --- 2 and 3. copy, then the list ------------------------------------------------------


def now() -> float:
    return time.time()


def _utc(at: float) -> datetime:
    return datetime.fromtimestamp(at, UTC)


def utc_now() -> str:
    return _utc(now()).isoformat()


def batch_time(at: float) -> str:
    """The start of a batch's name, so names sort by time."""
    return f"batch-{_utc(at):%Y%m%dT%H%M%S%fZ}"


def _batch_name(at: float) -> str:
    """Never used twice: a second copy into one batch would not replace a file and
    would still look like a success."""
    return f"{batch_time(at)}-{secrets.token_hex(3)}"


def _cut(
    files: Sequence[Listed], new: frozenset[str], max_bytes: int, max_files: int
) -> list[list[Listed]]:
    """Batches of a limited size, so a cut costs one batch. A file over the limit
    goes alone. No files at all is still one batch, with an empty list."""
    batches: list[list[Listed]] = [[]]
    size = 0
    for one in files:
        more = one.size if one.path in new else 0
        if batches[-1] and (len(batches[-1]) >= max_files or size + more > max_bytes):
            batches.append([])
            size = 0
        batches[-1].append(one)
        size += more
    return batches


def _copy(home: Home, one: Listed, batch: Path) -> str | None:
    """Copy one listed file into the batch, or say why it could not be read. A write
    that fails raises: with no room or no server, the whole send fails."""
    rel = one.path.partition("/")[2]
    source = home.path / rel
    try:
        if not os.path.lexists(source):
            return GONE
        if not inside(home.path, rel):
            return LINK
        data = b"".join(store.file_blocks(source, one.size))
    except FileNotFoundError:
        return GONE
    except OSError:
        return UNREADABLE
    target = batch / FILES_DIR / one.path
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        store.atomic_write(target, data)
    except OSError as exc:
        if exc.errno == errno.ENAMETOOLONG:
            return LONG_NAME  # this file's own fault: the others can still go
        raise
    os.utime(target, ns=(one.mtime_ns, one.mtime_ns))
    return None


class Drop(Protocol):
    """Where batches go: the one place that knows how files travel. Both raise when the
    place cannot take them; then the batch has no list, and is not used."""

    def copy(
        self, batch: str, homes: Mapping[str, Home], files: Sequence[Listed]
    ) -> list[NotSent]:
        """Put these files under the batch's files/ folder, and name each one left out."""
        ...

    def finish(self, batch: str, data: bytes) -> None:
        """Write the batch's list: the very last write. From here on it is the server's."""
        ...


@dataclass(frozen=True)
class Folder:
    """A drop folder on this machine."""

    path: Path

    def copy(
        self, batch: str, homes: Mapping[str, Home], files: Sequence[Listed]
    ) -> list[NotSent]:
        place = self.path / batch
        place.mkdir(parents=True)
        left: list[NotSent] = []
        for one in files:
            why = _copy(homes[one.path.partition("/")[0]], one, place)
            if why:
                left.append(NotSent(one.path, why))
        return left

    def finish(self, batch: str, data: bytes) -> None:
        store.atomic_write(self.path / batch / LIST_FILE, data)


def _send_batch(
    homes: Mapping[str, Home],
    drop: Drop,
    files: Sequence[Listed],
    new: frozenset[str],
    *,
    full: bool,
    not_sent: Sequence[NotSent],
    unknown: tuple[str, ...],
    began: str,
    number: int,
    of: int,
) -> tuple[BatchList, _Waiting, int]:
    at = now()
    name = _batch_name(at)
    to_copy = [one for one in files if one.path in new]
    left = drop.copy(name, homes, to_copy)
    gone = {one.path for one in left}
    made = BatchList(
        batch=name,
        made=_utc(at).isoformat(),
        full=full,
        files=tuple(one for one in files if one.path not in gone),
        not_sent=(*not_sent, *left),
        unknown=unknown,
        began=began,
        number=number,
        of=of,
    )
    data = made.to_bytes()
    drop.finish(name, data)
    waiting = _Waiting(store.sha256_hex(data), at, {one.path: one for one in made.files})
    return made, waiting, len(to_copy) - len(left)


def _wait_for_lock(note_root: Path, wait_seconds: float) -> None:
    until = time.monotonic() + wait_seconds
    while not store.acquire_lock(note_root, LOCK):
        if time.monotonic() >= until:
            raise Busy(f"another send is still running after {wait_seconds:.0f} s")


def _new(note: _Note, files: Iterable[Listed]) -> frozenset[str]:
    return frozenset(
        one.path
        for one in files
        if (known := note.known(one.path)) is None or known.sha256 != one.sha256
    )


@dataclass(frozen=True)
class Plan:
    """What a send would do now."""

    listed: int
    copied: int
    size: int
    not_sent: tuple[NotSent, ...]


def plan(homes: Sequence[Home], note_root: Path, *, full: bool = False) -> Plan:
    """What `send` would list and copy. Writes nothing, and takes no lock."""
    note = _load_note(note_root)
    not_sent: list[NotSent] = []
    files = [one for home in homes for one in _list_home(home, note, full, not_sent)]
    new = _new(note, files)
    size = sum(one.size for one in files if one.path in new)
    return Plan(len(files), len(new), size, tuple(not_sent))


def send(
    homes: Sequence[Home],
    drop: Path | Drop,
    note_root: Path,
    *,
    receipt: bytes | None,
    full: bool = False,
    max_bytes: int = MAX_BATCH_BYTES,
    max_files: int = MAX_BATCH_FILES,
    wait_seconds: float = 3600,
    go_on: Callable[[], bool] = lambda: True,
) -> Sent:
    """One send, to a folder or to a `Drop`. `receipt` is the server's last word
    (`intake.receipt_bytes`), or None when it said nothing. A full send lists every
    file, read again, and copies each one whose hash was not sent before.

    Raises Busy when another send does not end in time, CutShort when `go_on` says no
    before a batch, and what the drop raises when it cannot be written (OSError for a
    folder): the unfinished batch has no list, so it is not used.
    """
    place = Folder(drop) if isinstance(drop, Path) else drop
    by_name = {home.name: home for home in homes}
    if len(by_name) != len(homes):
        raise ValueError("two homes have one name")
    _wait_for_lock(note_root, wait_seconds)
    try:
        began = utc_now()
        note = _load_note(note_root)
        _settle(note, receipt)
        not_sent: list[NotSent] = []
        files = [one for home in homes for one in _list_home(home, note, full, not_sent)]
        unknown = tuple(
            name for home in homes for name in _unknown(home) if name not in note.told
        )
        new = _new(note, files)
        if full:
            there = {one.path for one in files}
            note.confirmed = {k: v for k, v in note.confirmed.items() if k in there}
        done: list[BatchList] = []
        copied = 0
        parts = _cut(files, new, max_bytes, max_files)
        for number, part in enumerate(parts, 1):
            first = number == 1
            if not go_on():
                raise CutShort(f"stopped before batch {number} of {len(parts)}")
            made, waits, count = _send_batch(
                by_name,
                place,
                part,
                new,
                full=full,
                not_sent=not_sent if first else (),
                unknown=unknown if first else (),
                began=began,
                number=number,
                of=len(parts),
            )
            done.append(made)
            copied += count
            # After the list, never before: a batch the note waits on was sent.
            note.waiting[made.batch] = waits
            note.told.update(made.unknown)
            _save_note(note_root, note)
    finally:
        store.release_lock(note_root, LOCK)
    return Sent(
        batches=tuple(one.batch for one in done),
        listed=sum(len(one.files) for one in done),
        copied=copied,
        not_sent=tuple(row for one in done for row in one.not_sent),
        unknown=unknown,
    )
