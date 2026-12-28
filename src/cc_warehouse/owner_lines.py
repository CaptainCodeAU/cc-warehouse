"""The account-owner lines claude-switcher takes out of transcripts, and what two copies
of one session say apart from them. One place, because the archive's own writers, `ccw
holds` and the server's intake must all give the same answer."""

import json
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from cc_warehouse import store

# claude-switcher's own definition of the line it removes (its OwnerLines.swift).
# A line of any other shape is conversation until someone says otherwise.
_OWNER_REQUIRED = frozenset({"type", "sessionId", "accountUuid", "organizationUuid"})
_OWNER_KNOWN = _OWNER_REQUIRED | {"via"}


def is_owner_line(raw: bytes) -> bool:
    if b"session-owner" not in raw:
        return False
    try:
        pairs = json.loads(raw, object_pairs_hook=tuple)
    except ValueError:
        return False
    if not isinstance(pairs, tuple):
        return False
    items = cast(tuple[tuple[str, object], ...], pairs)
    keys = [key for key, _value in items]
    return (
        len(keys) == len(set(keys))
        and _OWNER_REQUIRED <= set(keys) <= _OWNER_KNOWN
        and all(isinstance(value, str) for _key, value in items)
        and ("type", "session-owner") in items
    )


@dataclass(frozen=True)
class LineFile:
    """The first `size` bytes of a file, read a line at a time: two copies of the
    largest transcript, whole, are more than the server's intake may hold (#11540)."""

    path: Path
    size: int

    def lines(self) -> Iterator[bytes]:
        """What `bytes.split(b"\\n")` gives, one held at a time."""
        left = self.size
        with self.path.open("rb") as handle:
            while line := handle.readline(left):
                left -= len(line)
                if not line.endswith(b"\n"):
                    yield line
                    return
                yield line[:-1]
        yield b""

    def starts_with(self, part: "LineFile") -> bool:
        # Which is longer, before either is read: the hash of the start decides (R1).
        return self.size >= part.size and (
            store.sha256_file(self.path, part.size) == store.sha256_file(part.path, part.size)
        )


def lacks_only_owner_lines(source: bytes | LineFile, archived: bytes | LineFile) -> bool:
    """True when `archived` with some session-owner lines taken out is exactly
    `source`: the same bytes in the same order, and nothing in `source` that the
    archive lacks. A source line that matches is always kept, so an owner line
    still in both is not counted as missing."""
    wanted = _every_line(source)
    want = next(wanted, None)
    for line in _every_line(archived):
        if want is not None and line == want:
            want = next(wanted, None)
        elif not is_owner_line(line):
            return False
    return want is None


def _every_line(copy: bytes | LineFile) -> Iterator[bytes]:
    return iter(copy.split(b"\n")) if isinstance(copy, bytes) else copy.lines()


def _says(line: bytes) -> bool:
    return bool(line) and not is_owner_line(line)


def _starts_with(whole: bytes | LineFile, part: bytes | LineFile) -> bool:
    if isinstance(whole, bytes):
        return isinstance(part, bytes) and whole.startswith(part)
    return isinstance(part, LineFile) and whole.starts_with(part)


def has_every_line(whole: bytes | LineFile, part: bytes | LineFile) -> bool:
    """True when `whole` has every line of `part`, in order and as many times. A last
    line cut in half counts when the next line of `whole` starts with it. Give two of a
    kind: both bytes, or both files."""
    if _starts_with(whole, part):
        return True
    rest = filter(_says, _every_line(whole))
    last = b""  # held back: a last line may have no end yet
    for line in _every_line(part):
        if _says(last) and last not in rest:
            return False
        last = line
    return not _says(last) or next(rest, b"").startswith(last)


def grew_after_trimming(held: bytes, offered: bytes) -> bool:
    """True when `offered` says everything `held` says, and more. Such a copy can still
    be the smaller file: it lost its owner lines, then gained a short turn (#11540)."""
    return has_every_line(offered, held) and not has_every_line(held, offered)
