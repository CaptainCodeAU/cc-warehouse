"""Which sub-agents the archive already holds, so a sweep need not read them back (#8759).

A sub-agent has no catalog row, so the sweep's hash pre-filter never knew one: every
night it read every archived copy over the network to find it unchanged. This note, kept
on the local disk, is what the catalog is for a session: the sha256 of what was filed,
and where. It is written only after `archive.write_subagent` compared or wrote the bytes.

It is a note, never evidence (R5). Any doubt means the full read: an unreadable note, a
different archive root, a copy that is missing or cut short. And every copy is still
read in full at least once in `EVERY_DAYS`, a share of them each night, because that read
is what finds and heals a copy the drive damaged (#13012).

The sweep keeps a second note of the same kind for the side files of packed sessions,
where the copy is the session's folder (#13002).
"""

import json
from datetime import date
from pathlib import Path
from typing import cast

from cc_warehouse import store

FILED_FILE = "subagents-filed.json"

EVERY_DAYS = 7

# A sub-agent whose source is gone is never offered again; its line goes after this.
_FORGET_DAYS = 2 * EVERY_DAYS


def today() -> int:
    """The day number the note counts in. A function so a test can move it."""
    return date.today().toordinal()


def key_of(payload: bytes, meta: bytes | None, companions: tuple[tuple[str, bytes], ...]) -> str:
    """One hash over everything that is filed for a sub-agent (R1): a changed
    `meta.json` or companion is a different key, so it is offered again."""
    parts = [f"payload {store.sha256_hex(payload)}"]
    if meta is not None:
        parts.append(f"meta {store.sha256_hex(meta)}")
    parts.extend(f"{name} {store.sha256_hex(data)}" for name, data in companions)
    return store.sha256_hex("\n".join(parts).encode())


def due(key: str, read_on: int, day: int) -> bool:
    """Is this copy's full read due on `day`? Its own day of the week, set by its
    hash so the reads spread out, or any day once `EVERY_DAYS` have passed."""
    if day == read_on:
        return False
    return (
        day < read_on  # the clock went back: the note's dates mean nothing
        or day - read_on >= EVERY_DAYS
        or int(key[:8], 16) % EVERY_DAYS == day % EVERY_DAYS
    )


class FiledSubagents:
    """The note, loaded once per sweep and saved once at the end of its pass."""

    def __init__(
        self, warehouse_root: Path, archive_root: Path, name: str = FILED_FILE
    ) -> None:
        self.name = name
        self._path = warehouse_root / name
        self._archive_root = archive_root
        self._day = today()
        self._rows: dict[str, tuple[str, int, int]] = {}  # key -> path, bytes, day read
        self._changed = False
        self._load()
        self._key_at = {row[0]: key for key, row in self._rows.items()}

    def _load(self) -> None:
        try:
            loaded: object = json.loads(self._path.read_bytes())
            record = cast(dict[str, object], loaded)
            if record["archive_root"] != str(self._archive_root):
                return
            rows = cast(dict[str, list[object]], record["filed"])
            self._rows = {
                key: (str(path), int(cast(int, size)), int(cast(int, day)))
                for key, (path, size, day) in rows.items()
            }
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            self._rows = {}  # no note, or not one we can read: every copy is read

    def holds(self, key: str) -> Path | None:
        """The archived copy's folder when it need not be read tonight, else None.
        Costs one stat: a copy that is gone or cut short is read, and refiled."""
        row = self._rows.get(key)
        if row is None or due(key, row[2], self._day):
            return None
        copy = self._archive_root / row[0]
        try:
            # R1 as amended: an ordering, never identity. "Is the copy shorter than
            # what was filed" can only send it to the full read; that the bytes are
            # the same was settled by hash when the line was written.
            if copy.stat().st_size < row[1]:
                return None
        except OSError:
            return None
        return copy.parent

    def agent_ids(self) -> set[str]:
        """Every sub-agent this note says is filed. A note, never evidence (R5): good
        for a count a person reads, never for skipping a write."""
        return {Path(row[0]).stem for row in self._rows.values()}

    def add(self, key: str, copy: Path, size: int) -> None:
        where = copy.relative_to(self._archive_root).as_posix()
        # One line per copy: when a longer version replaces it, the version it
        # replaced must be offered, and refused, in the open (F6).
        old = self._key_at.get(where)
        if old is not None and old != key:
            self._rows.pop(old, None)
        self._key_at[where] = key
        self._rows[key] = (where, size, self._day)
        self._changed = True

    def forget(self, key: str) -> None:
        if self._rows.pop(key, None) is not None:
            self._changed = True

    def save(self) -> None:
        if not self._changed:
            return
        kept = {
            key: list(row) for key, row in self._rows.items() if self._day - row[2] < _FORGET_DAYS
        }
        record = {"archive_root": str(self._archive_root), "filed": kept}
        store.atomic_write(self._path, (json.dumps(record, sort_keys=True) + "\n").encode())
        self._changed = False
