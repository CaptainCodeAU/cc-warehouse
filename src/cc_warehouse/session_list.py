"""One list of the archive's session files, for a reader far from the disk (#11540, stage 3).

The statistics page asks each day for the size and time of every session file. Over the
network that is a look into about 40,000 folders; beside the disk it takes seconds. So the
machine that keeps the archive writes the answer down once a night, and the counter reads it.

A list is believed only when all of it is there, it is of this archive, and it is fresh.
Anything else is `Unusable`, with the reason in plain words, and the reader looks for itself:
a list may cost time when it is wrong, never a session.
"""

import json
import os
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from cc_warehouse import archive, store

FILE = "_session-files.json"
# A later form that an older reader would misread gets another number.
_FORM = 1
# A nightly list, and half a day for a night that ran late. As `ccw health` has it.
MAX_AGE_HOURS = 36
# Two machines' clocks are never the same.
_AHEAD_HOURS = 0.25
_JSONL = ".jsonl"


class Unusable(Exception):
    """This list must not be counted from, and why."""


@dataclass(frozen=True)
class Entry:
    """One session file: its path from the archive's root, its size and its time."""

    path: str
    size: int
    mtime_ns: int


@dataclass(frozen=True)
class Listing:
    """`root` is the folder the list was made from, as the machine that made it names it."""

    at: datetime
    root: str
    entries: list[Entry]


def _folders(place: str) -> list[os.DirEntry[str]]:
    with os.scandir(place) as found:
        return sorted((one for one in found if one.is_dir()), key=lambda one: one.name)


def _jsonl(place: str) -> list[os.DirEntry[str]]:
    with os.scandir(place) as found:
        return sorted(
            (one for one in found if one.name.endswith(_JSONL) and one.is_file()),
            key=lambda one: one.name,
        )


def _below(place: str) -> Iterator[tuple[tuple[str, ...], os.DirEntry[str]]]:
    """Every session file below `place`, with the names that lead to it."""
    with os.scandir(place) as found:
        entries = list(found)
    for one in entries:
        if one.is_dir(follow_symlinks=False):
            for names, file in _below(one.path):
                yield (one.name, *names), file
        elif one.name.endswith(_JSONL) and one.is_file():
            yield (one.name,), one


def look(root: Path) -> list[Entry]:
    """Every session's and sub-agent's transcript, in the order of their names. Raises
    OSError when any folder cannot be listed: a short list would read as a whole one."""
    rows: list[Entry] = []

    def add(names: tuple[str, ...], file: os.DirEntry[str]) -> None:
        found = file.stat()
        rows.append(Entry("/".join(names), found.st_size, found.st_mtime_ns))

    for label in _folders(str(root)):
        if label.name.startswith("_") or label.name == "locks":
            continue
        for folder in _folders(label.path):
            at = (label.name, folder.name)
            for file in _jsonl(folder.path):
                add((*at, file.name), file)
            agents = os.path.join(folder.path, archive.SUBAGENTS_DIR)
            if os.path.isdir(agents):
                for names, file in sorted(_below(agents), key=lambda one: one[0]):
                    add((*at, archive.SUBAGENTS_DIR, *names), file)
    return rows


def _marker(root: Path) -> object:
    return json.loads((root / archive.ROOT_MARKER).read_bytes())


def write(root: Path, at: datetime) -> int:
    """Put the list in `root`, whole or not at all; how many files it names. Raises OSError,
    and ValueError for a marker that cannot be read."""
    marker = _marker(root)
    rows = look(root)
    listing = {
        "form": _FORM,
        "at": at.astimezone(UTC).isoformat(),
        "root": str(root),
        "archive": marker,
        "files": [[row.path, row.size, row.mtime_ns] for row in rows],
    }
    store.atomic_write(root / FILE, (json.dumps(listing) + "\n").encode())
    return len(rows)


def _entry(row: object) -> Entry:
    match row:
        case [str() as path, int() as size, int() as at] if size >= 0:
            parts = path.split("/")
            # Never out of the archive, and deep enough to be in a session's folder.
            if len(parts) >= 3 and not {"", ".", ".."} & set(parts):
                return Entry(path, size, at)
        case _:
            pass
    raise Unusable("the list has another form than this version reads")


def read(root: Path, now: datetime, place: Path | None = None) -> Listing:
    """The list in `root`, or the one at `place`, for the archive at `root`. Raises
    `Unusable`."""
    place = place or root / FILE
    try:
        loaded: object = json.loads(place.read_bytes())
        ours = _marker(root)
    except FileNotFoundError as exc:
        raise Unusable(f"there is no list at {exc.filename}") from exc
    except (OSError, ValueError) as exc:
        raise Unusable(f"the list at {place} cannot be read: {exc}") from exc
    row = cast("dict[str, object]", loaded) if isinstance(loaded, dict) else {}
    files, made_from = row.get("files"), row.get("root")
    try:
        at = datetime.fromisoformat(str(row.get("at")))
    except ValueError:
        at = None
    if (
        row.get("form") != _FORM
        or at is None
        or at.tzinfo is None
        or not isinstance(made_from, str)
        or not isinstance(files, list)
    ):
        raise Unusable("the list has another form than this version reads")
    if row.get("archive") != ours:
        raise Unusable(f"the list is of another archive, made from {made_from}")
    hours = (now - at).total_seconds() / 3600
    if hours > MAX_AGE_HOURS:
        raise Unusable(f"the list is {hours:.0f} h old")
    if hours < -_AHEAD_HOURS:
        raise Unusable("the list's time is in the future")
    return Listing(at, made_from, [_entry(one) for one in cast("list[object]", files)])
