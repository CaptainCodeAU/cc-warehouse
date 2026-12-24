"""`ccw holds`: which exact files does the archive hold? (cc-warehouse #11586)

Asked by a tool that is about to change a transcript in place (the weekly packing
of old sessions), so a wrong yes could cost the only whole copy. A line is a yes
only when, in this call, the source file AND an archived copy were both read in
full and both hash to the sum the caller gave (R1). The catalog and the manifests
are never asked: what a file's name and content say is used to pick which archived
files to read, and proves nothing.

One looser yes exists, only when the caller asks for it (Gavin, cc-warehouse 4c89dd3f
Q2: A, 25 Dec 2026): claude-switcher takes the `session-owner` lines out of the
transcripts on a machine, and the archive keeps them. With `owner_lines_may_be_missing`
an archived copy also counts when taking such lines out of it, and nothing else,
leaves exactly the source's bytes.

READ-ONLY: it opens no catalog, takes no lock and writes no file.
"""

import json
import os
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from cc_warehouse import archive, build, parallel, store
from cc_warehouse.parser import parse_session

_JSONL_SUFFIX = ".jsonl"

HELD = "held"
HELD_BUT_OWNER_LINES = "held but for session-owner lines"
NOT_HELD = "not in the archive"
SOURCE_DIFFERS = "source does not match its sum"
ERROR = "error"

# claude-switcher's own definition of the line it removes (its OwnerLines.swift).
# A line of any other shape is conversation until someone says otherwise.
_OWNER_REQUIRED = frozenset({"type", "sessionId", "accountUuid", "organizationUuid"})
_OWNER_KNOWN = _OWNER_REQUIRED | {"via"}


@dataclass(frozen=True)
class Answer:
    """One input line, what was found, and for an error why."""

    line: str
    verdict: str
    why: str = ""


def _is_owner_line(raw: bytes) -> bool:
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


def lacks_only_owner_lines(source: bytes, archived: bytes) -> bool:
    """True when `archived` with some session-owner lines taken out is exactly
    `source`: the same bytes in the same order, and nothing in `source` that the
    archive lacks. A source line that matches is always kept, so an owner line
    still in both is not counted as missing."""
    wanted = source.split(b"\n")
    at = 0
    for line in archived.split(b"\n"):
        if at < len(wanted) and line == wanted[at]:
            at += 1
        elif not _is_owner_line(line):
            return False
    return at == len(wanted)


def index_folders(archive_root: Path) -> dict[str, list[Path]]:
    """Every session folder, by the session name after its time stamp. A session
    filed under 2 labels has 2. Raises OSError when a folder cannot be listed: a
    part of the archive that was not looked at must not read as "not held"."""
    found: dict[str, list[Path]] = {}
    with os.scandir(archive_root) as labels:
        names = sorted(e.path for e in labels if e.is_dir() and e.name not in build.RESERVED_LABELS)
    for label in names:
        with os.scandir(label) as entries:
            for entry in entries:
                stem = entry.name.partition("_")[2]
                if stem and entry.is_dir():
                    found.setdefault(stem, []).append(Path(entry.path))
    return found


def _copies(
    archive_root: Path, folders: dict[str, list[Path]], source: Path, data: bytes, sha: str
) -> Iterator[Path]:
    """Archived files that may be this one, likeliest first."""
    for folder in folders.get(source.stem, []):
        yield folder / f"{source.stem}{_JSONL_SUFFIX}"
    session_uuid = parse_session(data).session_uuid
    agent = archive.agent_id_of(data)
    if agent is None:
        stem = build.session_stem(session_uuid, sha[:12])
        if stem != source.stem:
            for folder in folders.get(stem, []):
                yield folder / f"{stem}{_JSONL_SUFFIX}"
        return
    name = f"{agent}{_JSONL_SUFFIX}"
    for folder in folders.get(session_uuid or "", []):
        yield from (folder / archive.SUBAGENTS_DIR).glob(f"*/{name}")
    yield from (archive_root / build.component(archive.ORPHAN_LABEL)).glob(f"*/*/{name}")


def _answer(
    archive_root: Path, folders: dict[str, list[Path]], line: str, owner_ok: bool
) -> Answer:
    sha, tab, raw = line.partition("\t")
    if not tab or not raw or len(sha) != 64:
        return Answer(line, ERROR, "not a sha256, a TAB and a path")
    source = Path(raw)
    try:
        data = source.read_bytes()
    except OSError as exc:
        return Answer(line, ERROR, f"source unreadable: {exc}")
    if store.sha256_hex(data) != sha:
        return Answer(line, SOURCE_DIFFERS)
    trouble = ""
    for copy in _copies(archive_root, folders, source, data, sha):
        try:
            if not owner_ok:
                if store.sha256_on_drive(copy) == sha:
                    return Answer(line, HELD)
                continue
            archived = store.read_on_drive(copy)
            if store.sha256_hex(archived) == sha:
                return Answer(line, HELD)
            if lacks_only_owner_lines(data, archived):
                return Answer(line, HELD_BUT_OWNER_LINES)
        except FileNotFoundError:
            continue
        except OSError as exc:
            trouble = f"archived copy unreadable: {exc}"
    return Answer(line, ERROR, trouble) if trouble else Answer(line, NOT_HELD)


def answers(
    archive_root: Path, lines: Iterable[str], *, owner_lines_may_be_missing: bool = False
) -> Iterator[Answer]:
    """One Answer per line that is not blank, in order. Raises OSError when the
    archive cannot be listed."""
    asked = [line for line in lines if line.strip()]
    folders = index_folders(archive_root)

    def size(line: str) -> int:
        try:
            return Path(line.partition("\t")[2]).stat().st_size
        except OSError:
            return 0  # the read itself reports it

    for chunk in parallel.chunks(asked):
        reads = parallel.map_reads(
            lambda line: _answer(archive_root, folders, line, owner_lines_may_be_missing),
            chunk,
            weigh=size,
        )
        for line, read in zip(chunk, reads, strict=True):
            try:
                yield read.get()
            except Exception as exc:  # noqa: BLE001 - R10: name it, never a yes
                yield Answer(line, ERROR, f"{type(exc).__name__}: {exc}")
