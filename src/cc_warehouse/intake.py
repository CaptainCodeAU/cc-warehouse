"""Take a machine's batches in, on the server (#11540, stage 2). See `send.py`.

One folder per machine, all of it on one filesystem, because files move by rename:

    drop/<batch>/       what the machine added: files/<home>/..., then list.json
    keep/<home>/...     the good copy, laid out like Claude's own folder
    older/<path>/       versions a newer file took the place of
    clash/<path>/       a copy with lines the kept one lacks, and the other way round
    done/<batch>/       batches that were taken, with whatever was not kept
    receipt.json        what each batch came to, the last 50
    trimmed.json        copies that are held although their exact bytes are not

The machine can only add to drop/, and nothing it sent is trusted: every path is
checked again, and a file is held only when its bytes were read here and match.
Nothing is ever removed: a batch that is done moves aside.

What the way in must guarantee: when a batch's list is there, no copy into that
batch is still open. A kept file is the very file that was sent, moved.
"""

import json
import os
import re
import stat
import unicodedata
from collections import Counter
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path

from cc_warehouse import send, store
from cc_warehouse.owner_lines import LineFile, has_every_line, lacks_only_owner_lines

DROP_DIR = "drop"
KEEP_DIR = "keep"
OLDER_DIR = "older"
CLASH_DIR = "clash"
DONE_DIR = "done"
RECEIPT_FILE = "receipt.json"
TRIMMED_FILE = "trimmed.json"
LOCK = "intake"
KEEP_RECEIPTS = 50
# No machine's own batch comes near these: a list is about 20 MB at its full length.
MAX_LIST_BYTES = 100 * 10**6
MAX_FILE_BYTES = send.MAX_BATCH_BYTES

_BATCH = re.compile(r"batch-\d{8}T\d{12}Z-[0-9a-f]{6}")
_PACKED_SUFFIX = ".jsonl.zst"

# What became of a listed file. HELD needs no line of its own in the receipt.
HELD = "held"
TRIMMED = "held: only account-owner lines are missing"
SHORTER = "held: the kept copy has every line of it, and more"
CLASH = "held beside another copy: each has a line the other lacks"
MISSING = "missing"
DAMAGED = "damaged"
REFUSED = "refused"
# Apart from the rest, because it alerts at once: the machine's own check let it by.
LOGIN_FILE = "refused: a login file's name"
ERROR = "error"
_HELD_STATES = frozenset({HELD, TRIMMED, SHORTER, CLASH})


@dataclass(frozen=True)
class Row:
    """One listed file that is not plainly held."""

    path: str
    size: int
    mtime_ns: int
    state: str
    held: bool
    why: str = ""


@dataclass(frozen=True)
class Receipt:
    """What one batch came to. `ok`: every file on its list is held here."""

    batch: str
    list_sha256: str
    made: str
    full: bool
    ok: bool
    listed: int
    held: int
    files: tuple[Row, ...] = ()
    unlisted: tuple[str, ...] = ()
    error: str = ""


# --- the line test ---------------------------------------------------------------------


def _only_grows(path: str) -> bool:
    """A transcript or the prompt history. Project memory and tool results may
    shrink, whatever their names end in."""
    parts = path.split("/")[1:]
    if parts == [send.HISTORY_FILE]:
        return True
    return (
        parts[0] == "projects"
        and parts[-1].endswith(".jsonl")
        and send.MEMORY_DIR not in parts[2:3]
        and "tool-results" not in parts[3:4]
    )


# --- one batch -------------------------------------------------------------------------


def _read_json(path: Path) -> dict[str, object]:
    try:
        return send.as_row(json.loads(path.read_bytes()))
    except (OSError, ValueError, RecursionError):
        return {}


def _put(new: LineFile, target: Path, mtime_ns: int) -> None:
    """Place a checked file, with the date it has on its machine: the next copy
    compares with it. One that grew on its way is kept as far as it was listed."""
    target.parent.mkdir(parents=True, exist_ok=True)
    # Did it grow past the bytes its hash matched? Order only, never identity (R1).
    if new.path.lstat().st_size > new.size:
        listed = b"".join(store.file_blocks(new.path, new.size))
        store.atomic_write(target, listed, check=True)
    else:
        os.replace(new.path, target)
    os.utime(target, ns=(mtime_ns, mtime_ns))


def _whole(path: Path) -> LineFile:
    return LineFile(path, path.stat().st_size)


class _Batch:
    """The files of one batch, settled one by one against the good copy."""

    def __init__(self, place: Path, files: Path) -> None:
        self.place = place
        self.files = files
        # path -> [hash of the copy that is held, hash of the kept file, state]
        self.trimmed = _read_json(place / TRIMMED_FILE)
        self.trimmed_changed = False

    def settle(self, one: send.Listed) -> tuple[str, str]:
        """This file's state, and why when that needs saying."""
        source = self.files / one.path
        keep = self.place / KEEP_DIR / one.path
        if not os.path.lexists(source):
            return self._already(one, keep), ""
        found = source.lstat()
        if not send.inside(self.files, one.path) or not stat.S_ISREG(found.st_mode):
            return REFUSED, "a link, or not a plain file"
        if found.st_nlink != 1:
            return REFUSED, "a file with a second name"
        if one.size > MAX_FILE_BYTES:
            return REFUSED, "larger than any file taken here"
        new = self._checked(source, one)
        if new is None:
            return DAMAGED, ""
        if self._blocked(keep):
            return self._beside(one, new, by_lines=_only_grows(one.path)), ""
        if not os.path.lexists(keep):
            _put(new, keep, one.mtime_ns)
            return HELD, ""
        kept_sha = store.sha256_file(keep)
        if kept_sha == one.sha256:
            os.utime(keep, ns=(one.mtime_ns, one.mtime_ns))
            return HELD, ""
        if _only_grows(one.path):
            return self._by_lines(one, new, keep, kept_sha), ""
        if one.path.endswith(_PACKED_SUFFIX):
            # Neither copy can be read here, so neither may take the other's place.
            return self._beside(one, new), ""
        older = self.place / OLDER_DIR / one.path / kept_sha[:16]
        if not older.exists():
            older.parent.mkdir(parents=True, exist_ok=True)
            os.link(keep, older)
        _put(new, keep, one.mtime_ns)
        return HELD, ""

    def _blocked(self, keep: Path) -> bool:
        """A folder where this file goes, or a file where one of its folders goes."""
        if keep.is_dir():
            return True
        top = self.place / KEEP_DIR
        above = [folder for folder in keep.parents if top in folder.parents]
        return any(folder.exists() and not folder.is_dir() for folder in above)

    def _checked(self, source: Path, one: send.Listed) -> LineFile | None:
        """The file as far as the list says, which is all of it unless it grew on its
        way; None when those bytes are not the listed ones."""
        if store.sha256_file(source, one.size) != one.sha256:
            return None
        return LineFile(source, one.size)

    def _already(self, one: send.Listed, keep: Path) -> str:
        """A listed file that is not in the batch: held only if it is here now, read
        now. The machine leaves out what it was told is held, and a cut run may have
        moved it already."""
        if keep.is_file():
            kept_sha = store.sha256_file(keep)
            if kept_sha == one.sha256:
                return HELD
            for state in (TRIMMED, SHORTER):
                if self.trimmed.get(one.path) == [one.sha256, kept_sha, state]:
                    return state
        if any(store.sha256_file(copy) == one.sha256 for copy in self._clashes(one.path)):
            return CLASH
        return MISSING

    def _by_lines(self, one: send.Listed, new: LineFile, keep: Path, kept_sha: str) -> str:
        """Two copies of a file that only grows: the one with every line of the other
        stays. Length does not matter, and account-owner lines do not count."""
        kept = _whole(keep)
        state = ""
        if lacks_only_owner_lines(new, kept):
            state = TRIMMED
        elif not lacks_only_owner_lines(kept, new) and has_every_line(kept, new):
            state = SHORTER
        if state:
            self.trimmed[one.path] = [one.sha256, kept_sha, state]
            self.trimmed_changed = True
            return state
        if not has_every_line(new, kept):
            return self._beside(one, new, by_lines=True)
        _put(new, keep, one.mtime_ns)
        return HELD

    def _clashes(self, path: str) -> list[Path]:
        folder = self.place / CLASH_DIR / path
        if not folder.is_dir():
            return []
        return sorted(p for p in folder.iterdir() if not store.is_temp_name(p.name))

    def _beside(self, one: send.Listed, new: LineFile, *, by_lines: bool = False) -> str:
        """Keep a copy that neither replaces the kept one nor is held by it. The same
        copy grown later takes its own place there, so one clash stays one."""
        for copy in self._clashes(one.path):
            if store.sha256_file(copy) == one.sha256:
                return CLASH
            if by_lines and has_every_line(new, _whole(copy)):
                _put(new, copy, one.mtime_ns)
                return CLASH
        _put(new, self.place / CLASH_DIR / one.path / one.sha256[:16], one.mtime_ns)
        return CLASH

    def unlisted(self, listed: frozenset[str]) -> Iterator[str]:
        """Everything in the batch that its list does not name."""
        for folder, folders, names in os.walk(self.files):
            links = [name for name in folders if os.path.islink(os.path.join(folder, name))]
            for name in (*links, *names):
                path = Path(folder, name).relative_to(self.files).as_posix()
                if path not in listed:
                    yield path


def _same_name(path: str) -> str:
    """Two paths with one answer here would be one file on a Mac."""
    return unicodedata.normalize("NFC", path).casefold()


def _receipt(
    batch: str,
    data: bytes,
    *,
    listed: int = 0,
    rows: tuple[Row, ...] = (),
    unlisted: tuple[str, ...] = (),
    full: bool = False,
    error: str = "",
) -> Receipt:
    lost = sum(not row.held for row in rows)
    return Receipt(
        batch=batch,
        list_sha256=store.sha256_hex(data),
        made=send.utc_now(),
        full=full,
        ok=not error and lost == 0,
        listed=listed,
        held=listed - lost,
        files=rows,
        unlisted=unlisted,
        error=error,
    )


def _too_much(folder: Path) -> str:
    """Why a batch is not looked at, asked of the disk and not of its list: no sender of
    ours goes over its own limits. Stops at the first one that is over."""
    count = size = 0
    for at, _folders, names in os.walk(folder):
        for name in names:
            count += 1
            size += os.lstat(os.path.join(at, name)).st_size
            if count > send.MAX_BATCH_FILES + 1:  # its list is one more
                return f"it holds more than {send.MAX_BATCH_FILES:,} files"
            if size > send.MAX_BATCH_BYTES + MAX_LIST_BYTES:
                return f"it holds more than {send.MAX_BATCH_BYTES:,} bytes"
    return ""


def _take(place: Path, folder: Path) -> Receipt:
    data = b""
    try:
        if not send.inside(folder, send.LIST_FILE):
            raise ValueError("the list is a link")
        if not send.inside(folder, send.FILES_DIR):
            raise ValueError("the files folder is a link")
        if why := _too_much(folder):
            raise ValueError(why)
        # A limit on what is read, not a word about what it is (R1).
        if (folder / send.LIST_FILE).stat().st_size > MAX_LIST_BYTES:
            raise ValueError("it is larger than any list a machine makes")
        data = (folder / send.LIST_FILE).read_bytes()
        made = send.read_list(data)
        if made.batch != folder.name:
            raise ValueError("the list names another batch")
        if len(made.files) > send.MAX_BATCH_FILES:
            raise ValueError(f"it names more than {send.MAX_BATCH_FILES:,} files")
    except (OSError, ValueError) as exc:
        return _receipt(folder.name, data, error=f"the list could not be used: {exc}")
    batch = _Batch(place, folder / send.FILES_DIR)
    unlisted = tuple(sorted(batch.unlisted(frozenset(one.path for one in made.files))))
    names = Counter(_same_name(one.path) for one in made.files)
    rows: list[Row] = []
    for one in made.files:
        state, why = REFUSED, send.refusal(one.path) or ""
        if not why and names[_same_name(one.path)] > 1:
            why = "another file on the list has the same name, but for its case"
        if why == send.REFUSED_NAME:
            state = LOGIN_FILE
        if not why:
            try:
                state, why = batch.settle(one)
            except Exception as exc:  # noqa: BLE001 - R10: name it, and go on
                state, why = ERROR, f"{type(exc).__name__}: {exc}"
        if state != HELD:
            held = state in _HELD_STATES
            rows.append(Row(one.path, one.size, one.mtime_ns, state, held, why))
    if batch.trimmed_changed:
        store.atomic_write(place / TRIMMED_FILE, json.dumps(batch.trimmed).encode("ascii"))
    return _receipt(
        folder.name,
        data,
        listed=len(made.files),
        rows=tuple(rows),
        unlisted=unlisted,
        full=made.full,
    )


# --- every batch -----------------------------------------------------------------------


def _set_aside(place: Path, folder: Path) -> None:
    """Move a batch out of the way. One that will not move is named, tried again next
    time, and never stops the batches after it."""
    target = place / DONE_DIR / folder.name
    target.parent.mkdir(parents=True, exist_ok=True)
    count = 1
    while os.path.lexists(target):
        count += 1
        target = target.with_name(f"{folder.name}.{count}")
    try:
        os.replace(folder, target)
    except OSError as exc:
        store.note_write_fault(f"a batch could not be moved aside: {folder}: {exc}")


def receipt_bytes(place: Path) -> bytes | None:
    """What a machine gets when it asks: the last receipts of its own batches."""
    try:
        return (place / RECEIPT_FILE).read_bytes()
    except FileNotFoundError:
        return None


def _saved_receipts(place: Path) -> list[dict[str, object]]:
    try:
        saved = _read_json(place / RECEIPT_FILE).get("receipts", [])
        return [send.as_row(row) for row in send.as_rows(saved)]
    except ValueError:
        return []


def _shut(folder: Path) -> bool:
    """The gate shuts a batch while its sender may still be writing to it. That one is
    waiting, not cut and not broken: it is left where it is, and says nothing."""
    try:
        with os.scandir(folder):
            return False
    except PermissionError:
        return True


def take(place: Path) -> tuple[Receipt, ...]:
    """Take every finished batch in, oldest first, and return their receipts.

    The order survives a cut at any point: the files, all of it onto the disk, the
    receipt, then the batch aside. Run again, a file that already moved is found by
    its hash, and a batch that already has its receipt only moves.
    """
    if not store.acquire_lock(place, LOCK):
        raise send.Busy("another intake is running")
    try:
        receipts = _saved_receipts(place)
        taken = {str(row.get("batch")) for row in receipts}
        drop = place / DROP_DIR
        folders = [
            path
            for path in (sorted(drop.iterdir()) if drop.is_dir() else [])
            if _BATCH.fullmatch(path.name)
            and path.is_dir()
            and not path.is_symlink()
            and not _shut(path)
        ]
        out: list[Receipt] = []
        unfinished: list[Path] = []
        for folder in folders:
            if folder.name not in taken:
                if not os.path.lexists(folder / send.LIST_FILE):
                    unfinished.append(folder)
                    continue
                receipt = _take(place, folder)
                out.append(receipt)
                receipts.append(asdict(receipt))
                taken.add(folder.name)
                os.sync()
                data = json.dumps({"receipts": receipts[-KEEP_RECEIPTS:]}, indent=1)
                store.atomic_write(place / RECEIPT_FILE, data.encode("ascii"))
                os.sync()
            _set_aside(place, folder)
        # A machine sends one batch at a time, so one with no list that is older
        # than a finished batch was cut, and will never be finished. A name dated
        # after now says nothing about which came first.
        until = send.batch_time(send.now())
        newest = max((name for name in taken if name < until), default="")
        for folder in unfinished:
            if folder.name < newest:
                _set_aside(place, folder)
        return tuple(out)
    finally:
        store.release_lock(place, LOCK)
