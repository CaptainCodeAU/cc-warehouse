"""Object store primitives: hashing, the write primitive, put/get/has, verify walk, locks.

Slice 1 (the trial run). DESIGN sections 1-2 and 13; rules R1, R2, R4, R14.
"""

import errno
import hashlib
import os
import re
import stat
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast

try:  # POSIX. Without it, locks use the labelled PID FALLBACK below.
    import fcntl
except ImportError:  # pragma: no cover - not reached on macOS or Linux
    fcntl = None

# Address grammar (DESIGN section 1): objects/<hh>/<64-hex><ext>. Both address
# parts are validated before any path is built from them (F4/F9); nothing
# outside this grammar is ever treated as a stored object.
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_EXT_RE = re.compile(r"(?:\.[A-Za-z0-9]+)*")
_OBJECT_NAME_RE = re.compile(r"([0-9a-f]{64})(?:\.[A-Za-z0-9]+)*")
# Lock names are plain filename tokens (F9): no separators, no leading dot.
# The dot-prefixed namespace inside locks/ is reserved for acquire_lock's
# scratch and takeover files.
_LOCK_NAME_RE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*")

# Bound on acquire_lock's contend-and-retry loop; when contention exhausts it,
# acquire refuses conservatively (R5) instead of spinning.
_ACQUIRE_ATTEMPTS = 8


@dataclass(frozen=True)
class PutResult:
    sha256: str
    created: bool
    path: Path


@dataclass(frozen=True)
class VerifyResult:
    path: Path
    expected_sha256: str
    actual_sha256: str
    ok: bool


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# Bytes held at a time by the readers below (#12213).
FILE_BLOCK_BYTES = 1024 * 1024


def file_blocks(path: Path, limit: int | None = None) -> Iterator[bytes]:
    """A file's bytes in pieces, at most its first `limit`. One open: a file
    replaced meanwhile (every writer here renames into place) is read as it was."""
    left = limit
    with path.open("rb") as handle:
        while left is None or left > 0:
            size = FILE_BLOCK_BYTES if left is None else min(FILE_BLOCK_BYTES, left)
            block = handle.read(size)
            if not block:
                return
            if left is not None:
                left -= len(block)
            yield block


def passing(blocks: Iterable[bytes], update: Callable[[bytes], object]) -> Iterator[bytes]:
    """`blocks` unchanged, each given to `update` (a digest's) as it passes: one
    read of a file for its hash and for whatever consumes it."""
    for block in blocks:
        update(block)
        yield block


def sha256_file(path: Path, limit: int | None = None) -> str:
    """`sha256_hex` of a file's bytes (its first `limit`), never holding them."""
    digest = hashlib.sha256()
    for block in file_blocks(path, limit):
        digest.update(block)
    return digest.hexdigest()


def sha256_on_drive(path: Path) -> str:
    """`sha256_file`, read past this machine's file cache where the system allows
    it, so the answer is about what the drive holds (#11586, #13012)."""
    digest = hashlib.sha256()
    with path.open("rb", buffering=0) as handle:
        _past_cache(handle.fileno())
        while block := handle.read(FILE_BLOCK_BYTES):
            digest.update(block)
    return digest.hexdigest()


def read_on_drive(path: Path) -> bytes:
    """The whole file, read past this machine's file cache where it can be."""
    with path.open("rb", buffering=0) as handle:
        _past_cache(handle.fileno())
        return b"".join(iter(lambda: handle.read(FILE_BLOCK_BYTES), b""))


# The name `atomic_write`'s mkstemp gives its temp file: `.<name>.<8 chars>.tmp`,
# 8 from tempfile's own alphabet. Owned here, beside the one writer that makes
# such files, so nothing else re-derives the shape (R9).
_TEMP_NAME = re.compile(r"^\..+\.[a-z0-9_]{8}\.tmp$")


def is_temp_name(name: str) -> bool:
    """True for a file name shaped like `atomic_write`'s own half-finished temp
    file (W-20260929-A82). Such a file is never data: it is a write in flight,
    or one a killed process left behind. Nothing records it; nothing deletes it
    either (R4), it is only reported."""
    return bool(_TEMP_NAME.match(name))


# A write larger than one piece goes to disk in pieces, past this machine's file
# cache where the system allows it (#13012): on 25 Dec 2026 a 225 MB write to the
# network drive lost 117 page-aligned blocks, and write and fsync both reported
# success. Measured that day on the same drive: 9 to 26 s in pieces, 15 to 17 s whole.
WRITE_PIECE_BYTES = 8 * 1024 * 1024
# How many times a checked write is tried before it raises.
_CHECKED_TRIES = 3
_COMPARE_BYTES = 16 * 1024

_write_faults: list[tuple[str, str]] = []


def note_write_fault(message: str) -> None:
    """Remember a damaged write or a healed copy, with the time it was seen, for
    the CLI to log (`take_write_faults`). This module knows no warehouse root."""
    _write_faults.append((datetime.now(UTC).isoformat(), message))


def take_write_faults() -> list[tuple[str, str]]:
    """This process's (time, message) faults since the last call, and forget them."""
    out = list(_write_faults)
    _write_faults.clear()
    return out


def _past_cache(fd: int) -> None:
    """Best effort: make this descriptor's reads and writes skip the file cache."""
    try:
        no_cache = cast(int | None, getattr(fcntl, "F_NOCACHE", None))
        if fcntl is not None and no_cache is not None:  # macOS
            fcntl.fcntl(fd, no_cache, 1)
        elif sys.platform == "linux":
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    except OSError:
        pass


def _write_all(fd: int, data: bytes) -> None:
    if len(data) > WRITE_PIECE_BYTES:
        _past_cache(fd)
    left = memoryview(data)
    while left:
        left = left[os.write(fd, left[:WRITE_PIECE_BYTES]) :]
    os.fsync(fd)


def _damage(path: Path, data: bytes) -> str | None:
    """None when the file, opened again and read past the cache, is exactly
    `data`; otherwise which bytes differ, for the log."""
    ranges: list[list[int]] = []
    zeros = True
    meant = memoryview(data)
    at = 0
    with path.open("rb", buffering=0) as handle:
        _past_cache(handle.fileno())
        while block := handle.read(FILE_BLOCK_BYTES):
            if block != meant[at : at + len(block)]:
                for start in range(0, len(block), _COMPARE_BYTES):
                    part = block[start : start + _COMPARE_BYTES]
                    if part == meant[at + start : at + start + len(part)]:
                        continue
                    zeros = zeros and not any(part)
                    if ranges and ranges[-1][1] == at + start:
                        ranges[-1][1] += len(part)
                    else:
                        ranges.append([at + start, at + start + len(part)])
            at += len(block)
    if at == len(data) and not ranges:
        return None
    if at != len(data):
        return f"{at} bytes on disk, {len(data)} written"
    shown = ", ".join(f"{first}-{last}" for first, last in ranges[:20])
    more = f" and {len(ranges) - 20} more" if len(ranges) > 20 else ""
    kind = "zeros" if zeros else "wrong bytes"
    return f"{kind} in {len(ranges)} range(s): {shown}{more}"


def only_zeroed(held: bytes, offered: bytes) -> bool:
    """True when `held` is `offered` with some bytes turned to zero and nothing
    else different: the shape of a lost write (#13012). Replacing it then loses
    nothing, because every byte that says something is in `offered` too. False for
    equal bytes, for unequal sizes, and for any other difference (R5)."""
    if len(held) != len(offered) or held == offered:
        return False
    for start in range(0, len(held), _COMPARE_BYTES):
        have = held[start : start + _COMPARE_BYTES]
        want = offered[start : start + _COMPARE_BYTES]
        if have != want and any(h and h != w for h, w in zip(have, want, strict=True)):
            return False
    return True


def atomic_write(path: Path, data: bytes, *, check: bool = False) -> None:
    """The one sanctioned file-write primitive: tmp file in the same dir, then os.replace.

    Overwriting PRESERVES the target's mode (decided 2026-07-19, principal): os.replace
    substitutes a new inode, and mkstemp creates it 0600, so without this an existing
    file silently changed permissions on every rewrite (an executable lost +x, a
    group-readable memory file became owner-only). A brand-new file keeps mkstemp's
    restrictive default; only an existing target's mode is carried over.

    `check` (#13012) is for bytes that must not be lost: a transcript, a sub-agent,
    any file copied from its source. The temp file is closed, opened again and read
    past the cache, and replaces the target only when it holds exactly `data`. A
    damaged one is written again, then raises OSError, and the old target stays.
    A generated page is not checked: it can be drawn again, and the extra read
    costs about 60 ms a file on the network drive.
    """
    # Never `._...`: Samba on the archive share refuses any name starting with
    # `._` (macOS metadata), so `_index.md` failed with EACCES (2026-11-02). The
    # extra `ccw` keeps the shape `is_temp_name` knows.
    lead = ".ccw" if path.name.startswith("_") else "."
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f"{lead}{path.name}.", suffix=".tmp")
    try:
        _write_all(fd, data)
    finally:
        os.close(fd)
    if check:
        _prove(Path(tmp), path, data)
    try:
        os.chmod(tmp, stat.S_IMODE(os.stat(path).st_mode))
    except OSError:
        pass  # no existing target (or an unreadable one): keep the safe default
    os.replace(tmp, path)


def _prove(tmp: Path, target: Path, data: bytes) -> None:
    """Raise unless `tmp` holds `data`, writing it again while tries are left."""
    for attempt in range(1, _CHECKED_TRIES + 1):
        damage = _damage(tmp, data)
        if damage is None:
            return
        note_write_fault(
            f"damaged write, try {attempt} of {_CHECKED_TRIES}: {target}: {damage}"
        )
        # On the last try this empties the file: nothing deletes it (R4), and a
        # damaged copy of a large session must not stay behind on every attempt.
        fd = os.open(tmp, os.O_WRONLY | os.O_TRUNC)
        try:
            if attempt < _CHECKED_TRIES:
                _write_all(fd, data)
        finally:
            os.close(fd)
    raise _not_kept(target)


def _not_kept(target: Path) -> OSError:
    return OSError(
        errno.EIO,
        f"the drive did not keep what was written, {_CHECKED_TRIES} times; not replaced",
        str(target),
    )


def atomic_copy(source: Path, target: Path, size: int) -> None:
    """Place the first `size` bytes of `source` at `target` without ever holding them:
    a checked `atomic_write` for a file too large for memory (#13645). The copy is read
    back past the cache, and replaces `target` only when it is what was read."""
    lead = ".ccw" if target.name.startswith("_") else "."
    fd, name = tempfile.mkstemp(dir=target.parent, prefix=f"{lead}{target.name}.", suffix=".tmp")
    os.close(fd)
    tmp = Path(name)
    for attempt in range(1, _CHECKED_TRIES + 1):
        digest = hashlib.sha256()
        with tmp.open("wb") as handle:
            for block in passing(file_blocks(source, size), digest.update):
                handle.write(block)
            handle.flush()
            os.fsync(handle.fileno())
        if sha256_on_drive(tmp) == digest.hexdigest():
            break
        note_write_fault(f"damaged copy, try {attempt} of {_CHECKED_TRIES}: {target}")
    else:
        # Emptied, never deleted (R4), as in `_prove`.
        os.close(os.open(tmp, os.O_WRONLY | os.O_TRUNC))
        raise _not_kept(target)
    try:
        os.chmod(tmp, stat.S_IMODE(os.stat(target).st_mode))
    except OSError:
        pass  # no existing target: keep mkstemp's safe default
    os.replace(tmp, target)


def write_if_changed(path: Path, data: bytes, *, check: bool = False) -> bool:
    """atomic_write, skipped when the target already holds the same bytes.

    Returns True when it wrote. The compare reads the full file, never a size
    or mtime proxy (F1); an unreadable target falls through to a write. One
    primitive rather than a copy per caller: ticket 37 found a third hand-
    rolled copy of this compare (write_subagent's meta.json), and the
    architecture board's C12 is exactly "one shared primitive, not three
    copies that drift". build.write_projection and archive's project sidecar
    and sub-agent writer all go through here.
    """
    try:
        if path.read_bytes() == data:
            return False
    except OSError:
        pass
    atomic_write(path, data, check=check)
    return True


def write_if_absent(path: Path, data: bytes) -> Literal["wrote", "unchanged", "refused"]:
    """Place COPIED SOURCE bytes at `path`, refusing to disturb anything already there.

    Ticket 38. The sibling of `write_if_changed`, and they differ in exactly one
    branch, on purpose. `write_if_changed` owns GENERATED files, so a target
    holding different bytes is stale and falls through to a write. This owns
    files copied out of `~/.claude` - a tool result, a workflow script - where a
    target holding different bytes means two different payloads claimed one name,
    and no rule in this project says which of them wins. Size cannot decide it
    either: a truncated capture and a full one are not "smaller and larger
    versions of a transcript", they are two files. So the conservative branch
    (R5) is the ONLY branch: keep what is there, write nothing, and return
    `refused` so the caller can record it (F6 - a refusal is never silent).

    An UNREADABLE target is also `refused`, the opposite direction from
    `write_if_changed`. There, "I cannot read it" resolves to "write a fresh
    one", which is right for a file that can be regenerated. Here the target may
    be the only copy of something, so "I cannot tell what is there" must never
    resolve to "overwrite it".

    The compare reads the full file, never a size or mtime proxy (F1). Directory
    creation is the caller's job: folding it in here would let a typo materialise
    a tree.
    """
    try:
        if path.read_bytes() == data:
            return "unchanged"
        return "refused"
    except FileNotFoundError:
        pass
    except OSError:
        return "refused"
    atomic_write(path, data, check=True)
    return "wrote"


def is_sha256_hex(value: str) -> bool:
    """True when value is exactly 64 lowercase hex chars (a sha256 digest).

    The one sha256-format check in the package (R9/F8): object_path and
    catalog.add_session both validate through this predicate, so identity never
    fractures on a case or length quirk (F1).
    """
    return _SHA256_RE.fullmatch(value) is not None


def object_path(root: Path, sha256: str, ext: str = ".jsonl") -> Path:
    """objects/<hh>/<sha256><ext> under the warehouse root.

    Both address parts are validated before the path is built: a malformed hash
    or ext raises ValueError rather than reaching the filesystem (F4/F9).
    """
    if not is_sha256_hex(sha256):
        raise ValueError(f"not a sha256 hex digest: {sha256!r}")
    if not _EXT_RE.fullmatch(ext):
        raise ValueError(f"not a valid object extension: {ext!r}")
    return root / "objects" / sha256[:2] / f"{sha256}{ext}"


def put(root: Path, data: bytes, ext: str = ".jsonl") -> PutResult:
    """Store a payload at its (sha256, ext) address; an address that already
    exists makes the put a no-op with created=False.

    Identity is the payload's own sha256 (R1). The ext is part of the address:
    the same bytes stored under a different ext occupy a distinct address.
    """
    digest = sha256_hex(data)
    path = object_path(root, digest, ext)
    if path.exists():
        return PutResult(digest, False, path)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, data, check=True)
    return PutResult(digest, True, path)


def has(root: Path, sha256: str, ext: str = ".jsonl") -> bool:
    return object_path(root, sha256, ext).exists()


def get(root: Path, sha256: str, ext: str = ".jsonl") -> bytes:
    """This object's bytes from the vault, addressed by its own hash.

    Raises a message NAMING THE HASH AND THE VAULT ROOT on any OSError (ticket
    37 Part B, slice 4a), not the bare `read_bytes()` failure. Still an OSError
    (constructed from the original's own errno, so Python still resolves it to
    the same concrete subclass -- e.g. FileNotFoundError) so the one caller
    that already catches OSError here (archive.py's `ccw archive` fallback)
    is unaffected.

    THE DEFECT THIS FIXES, traced 2026-09-09 to a real live incident (ticket
    37): the bare form's `repr()` drops the filename entirely
    (`FileNotFoundError(2, 'No such file or directory')`, confirmed by
    inspection -- only `str()` keeps it), and the one caller that surfaces
    this to an operator (`notify.report`'s error path, `cli.py`) formats with
    `repr()`. A `keep_objects=false` install with no `objects/` directory at
    all crashed a render with that bare, contextless message -- "something
    failed" with no way to tell what. A message built into the exception's own
    args survives either formatting.
    """
    path = object_path(root, sha256, ext)
    try:
        return path.read_bytes()
    except OSError as exc:
        detail = exc.strerror or str(exc)
        message = (
            f"no bytes for {sha256[:12]}{ext} in the vault at {root}"
            f" (objects/ {'missing' if not (root / 'objects').is_dir() else 'present'}: {detail})"
        )
        raise OSError(exc.errno, message) from exc


def verify_walk(root: Path) -> Iterator[VerifyResult]:
    """Re-hash every stored object against its address (the walk `ccw verify` wraps).

    Only files in the objects/<hh>/<64-hex><ext> layout are objects; anything
    else under objects/ (in-flight write tmp files, foreign litter) is skipped,
    not reported as corruption (F2/F7). An object that cannot be read is
    reported as a not-ok result and the walk continues (R5/R10).
    """
    objects = root / "objects"
    if not objects.is_dir():
        return
    for path in sorted(objects.rglob("*")):
        if not path.is_file():
            continue
        match = _OBJECT_NAME_RE.fullmatch(path.name)
        if match is None:
            continue
        expected = match.group(1)
        if path.parent.parent != objects or path.parent.name != expected[:2]:
            continue
        try:
            actual = sha256_hex(path.read_bytes())
        except OSError:
            yield VerifyResult(path=path, expected_sha256=expected, actual_sha256="", ok=False)
            continue
        yield VerifyResult(
            path=path,
            expected_sha256=expected,
            actual_sha256=actual,
            ok=actual == expected,
        )


def _validate_lock_name(name: str) -> None:
    """Reject lock names that are not plain filename tokens (F9): path
    separators, dot-relative segments, and the reserved dot prefix all raise."""
    if not _LOCK_NAME_RE.fullmatch(name):
        raise ValueError(f"not a valid lock name: {name!r}")


def _pid_is_alive(pid: int) -> bool:
    """PID FALLBACK ONLY (see `acquire_lock`). Conservative liveness probe for
    a recorded holder PID: anything short of a definite ESRCH counts as alive."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _read_lock_holder(lock: Path) -> int | None:
    """PID FALLBACK ONLY. The PID recorded in a lock file, or None when the
    content records no valid holder (empty, non-integer, non-ASCII, or
    non-positive). OSError propagates to the caller."""
    try:
        text = lock.read_text(encoding="ascii")
    except UnicodeDecodeError:
        return None
    try:
        pid = int(text.strip().split()[0]) if text.strip() else 0
    except ValueError:
        return None
    if pid <= 0:
        return None
    return pid


# Locks this process holds: lock path -> the open descriptor holding its
# flock. The descriptor IS the lock: closing it (release, or the process
# ending however it ends) is what frees it.
_HELD: dict[str, int] = {}

# How long an acquirer keeps retrying a would-block before reporting "held".
# A `lock_is_held` probe takes LOCK_SH for an instant; an acquirer landing in
# that instant must not tell a sweep that another sweep is running.
_ACQUIRE_RETRY_S = 1.0
_ACQUIRE_POLL_S = 0.02


def _open_lock_file(path: Path) -> int:
    """Open (creating if needed) a lock file for flocking. Its own function so
    a test can hand back a descriptor for an already-unlinked inode."""
    return os.open(path, os.O_RDWR | os.O_CREAT, 0o644)


def _same_file(fd: int, path: Path) -> bool:
    """True while `path` still names the inode `fd` has open."""
    try:
        on_disk = os.stat(path)
    except FileNotFoundError:
        return False
    held = os.fstat(fd)
    return (on_disk.st_dev, on_disk.st_ino) == (held.st_dev, held.st_ino)


def acquire_lock(root: Path, name: str) -> bool:
    """Take locks/<name>; False while another holder has it (R14).

    A kernel `flock` (W-20260929-A84; ruling: Gavin, "OS-released lock"). The
    descriptor stays open for the batch's life and the kernel drops the lock
    when it closes, however the holder ends: a clean release, an exception,
    SIGKILL, a crash. Nothing is recorded that can go stale, so no PID is
    trusted, reuse of a dead holder's PID means nothing, and no age rule can
    ever free a live holder's lock. What was here before (an O_EXCL file
    holding a PID, trusted through `os.kill(pid, 0)`) remains below only as
    the PID FALLBACK for a platform without `fcntl`.

    The file exists only while held: release unlinks it while still holding
    the flock, so an acquirer that wins a flock must check the path still
    names the inode it opened, and start again if not. After winning, the
    file gets this process's PID and the acquire time for a human to read
    (nothing parses them), and its mtime is set to the acquire moment, which
    `lock_acquired_at` reports.

    A would-block is retried for up to _ACQUIRE_RETRY_S, because a
    `lock_is_held` probe holds LOCK_SH for an instant.
    """
    _validate_lock_name(name)
    if fcntl is None:
        return _pid_acquire_lock(root, name)
    lock = root / "locks" / name
    lock.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + _ACQUIRE_RETRY_S
    while True:
        fd = _open_lock_file(lock)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            if time.monotonic() >= deadline:
                return False
            time.sleep(_ACQUIRE_POLL_S)
            continue
        except OSError:
            os.close(fd)
            return False  # cannot lock at all: refuse conservatively (R5)
        if not _same_file(fd, lock):
            os.close(fd)  # won an inode a release already unlinked: go again
            continue
        now = time.time()
        try:
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()} {now:.3f}\n".encode("ascii"))
        except OSError:
            pass  # the flock is what counts; the text is for humans
        try:
            # Separately from the text: `lock_acquired_at` promises this
            # mtime is the acquire moment, and a check that excuses files
            # "written after the lock was taken" reads it. An old file's old
            # mtime must never survive a failed write.
            os.utime(lock, (now, now))
        except OSError:
            pass
        _HELD[str(lock)] = fd
        return True


def release_lock(root: Path, name: str) -> None:
    """Release locks/<name> if THIS process holds it; otherwise do nothing (F3:
    only the acquire winner may release). The file is unlinked while the flock
    is still held, then the descriptor is closed, so no other process can be
    left holding a lock on a file the path no longer names without noticing
    (see `acquire_lock`). Lock-file removal is on the sanctioned closed list
    (DESIGN section 13, R4)."""
    _validate_lock_name(name)
    if fcntl is None:
        _pid_release_lock(root, name)
        return
    lock = root / "locks" / name
    fd = _HELD.pop(str(lock), None)
    if fd is None:
        return
    try:
        if _same_file(fd, lock):
            lock.unlink(missing_ok=True)
    except OSError:
        pass
    finally:
        os.close(fd)


def lock_is_held(root: Path, name: str) -> bool:
    """True while some process holds locks/<name> (ticket 34).

    Asks without taking and without creating: opens the file only if it
    exists and tries LOCK_SH|LOCK_NB. Would-block means a holder has it; a
    granted shared lock is dropped at once. So `ccw doctor` and `ccw repair`
    can ask "is a batch running" without becoming a holder. A file nobody
    flocks (an old PID file, whatever PID it names) reads as NOT held.
    """
    _validate_lock_name(name)
    if fcntl is None:
        return _pid_lock_is_held(root, name)
    lock = root / "locks" / name
    if str(lock) in _HELD:
        return True
    try:
        fd = os.open(lock, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def lock_acquired_at(root: Path, name: str) -> float | None:
    """When the CURRENT holder of locks/<name> took it (the file's st_mtime,
    which `acquire_lock` sets to the acquire moment), or None when nobody
    holds it. A file nobody holds says nothing about any batch, so its mtime
    is never reported."""
    if not lock_is_held(root, name):
        return None
    try:
        return (root / "locks" / name).stat().st_mtime
    except OSError:
        return None


def held_lock_names(root: Path) -> list[str]:
    """Every lock name under locks/ that some process holds right now, sorted.
    Read-only (probes only). For `ccw doctor`'s `locks` line, so "reinstall
    when no batch is running" can be checked by eye."""
    try:
        entries = sorted(p.name for p in (root / "locks").iterdir())
    except OSError:
        return []
    held: list[str] = []
    for entry in entries:
        if not _LOCK_NAME_RE.fullmatch(entry):
            continue
        if lock_is_held(root, entry):
            held.append(entry)
    return held


# ---------------------------------------------------------------------------
# PID FALLBACK. Used ONLY where `fcntl` cannot be imported (not macOS, not
# Linux). It is the pre-A84 mechanism, unchanged: an O_EXCL file holding a PID,
# trusted through `os.kill(pid, 0)`, with the known weakness that a reused PID
# reads as a live holder. Kept so the package still locks on such a platform
# rather than not locking at all (ruling 2026-09-29, option (a)).
# ---------------------------------------------------------------------------


def _pid_acquire_lock(root: Path, name: str) -> bool:
    """PID FALLBACK. Take locks/<name> with O_EXCL semantics; the file holds
    the holder's ASCII PID. A lock whose recorded PID is dead, or whose
    content records no valid holder, is stale and taken over (DESIGN section
    13). Takeover is contention-losing (R14/F3): the stale file is renamed
    aside first, rename fails for every contender but one once the source is
    gone, and only the rename winner proceeds to re-contend the O_EXCL link."""
    lock = root / "locks" / name
    lock.parent.mkdir(parents=True, exist_ok=True)
    pid = os.getpid()
    scratch = lock.parent / f".{name}.pid.{pid}"
    aside = lock.parent / f".{name}.stale.{pid}"
    atomic_write(scratch, str(pid).encode("ascii"))
    try:
        for _ in range(_ACQUIRE_ATTEMPTS):
            try:
                os.link(scratch, lock)
                return True
            except FileExistsError:
                pass
            try:
                holder = _read_lock_holder(lock)
            except FileNotFoundError:
                continue
            except OSError:
                return False
            if holder is not None and _pid_is_alive(holder):
                return False
            try:
                os.rename(lock, aside)
            except FileNotFoundError:
                continue
            except OSError:
                return False
            try:
                fresh_holder = _read_lock_holder(aside)
            except OSError:
                fresh_holder = None
            if fresh_holder is not None and _pid_is_alive(fresh_holder):
                try:
                    os.link(aside, lock)
                except OSError:
                    pass
                aside.unlink(missing_ok=True)
                return False
            aside.unlink(missing_ok=True)
        return False
    finally:
        scratch.unlink(missing_ok=True)


def _pid_release_lock(root: Path, name: str) -> None:
    """PID FALLBACK. Remove locks/<name> when this process is the recorded
    holder; anything else is left in place (F3, R5)."""
    lock = root / "locks" / name
    try:
        holder = _read_lock_holder(lock)
    except OSError:
        return
    if holder != os.getpid():
        return
    lock.unlink(missing_ok=True)


def _pid_lock_is_held(root: Path, name: str) -> bool:
    """PID FALLBACK. True while locks/<name> names a live process."""
    lock = root / "locks" / name
    try:
        holder = _read_lock_holder(lock)
    except OSError:
        return False
    return holder is not None and _pid_is_alive(holder)
