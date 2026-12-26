"""How a batch travels to the server: rsync over ssh, as its gate allows (#11540).

The gate knows two things: the word `receipt`, and an rsync that only adds to one batch.
Each call opens its own connection and closes it, because the server takes a batch only
once the machine's login has nothing running. An rsync that ended well says nothing
about what the server holds: only the receipt does.
"""

import json
import os
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from cc_warehouse import send, store
from cc_warehouse.config import SendTarget

# A batch is at most 5 GB: a call this long hangs, or a line too slow to be of use.
CALL_LIMIT = 3 * 3600.0
# Bytes in one name on the server's disk. A Mac counts letters, so it allows more.
LONGEST_NAME = 255
# rsync: some files could not be sent, or were gone when their turn came.
SOME_NOT_SENT = frozenset({23, 24})

AWAY = "the server did not answer"
REFUSED = "the server refused it"
NO_ROOM = "the server has no room"
BROKE = "the copy did not end well"
NO_PROGRAM = "a program it needs could not be started"
NO_RECEIPT = "the server said something that is not a receipt"


class Failed(Exception):
    """A call failed. `said` is plain words, fit for any place; `detail` may hold a
    path or a host, and belongs in this machine's log only."""

    def __init__(self, said: str, detail: str = "") -> None:
        super().__init__(said)
        self.said = said
        self.detail = detail


@dataclass(frozen=True)
class _Done:
    code: int
    out: bytes
    err: str


def _failed(done: _Done) -> Failed:
    if "refused: " in done.err or "rrsync error" in done.err:
        said = REFUSED
    elif "No space left" in done.err or "quota exceeded" in done.err:
        said = NO_ROOM
    else:
        said = AWAY if done.code == 255 else BROKE
    return Failed(said, f"exit {done.code}: {done.err.strip()[-500:]}")


def _run(command: Sequence[str], data: bytes = b"") -> _Done:
    # Files, not pipes: rsync's own ssh may outlive a stopped rsync, and a pipe it
    # still holds would be waited on for ever.
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            code = subprocess.run(
                command,
                input=data,
                stdout=out,
                stderr=err,
                timeout=CALL_LIMIT,
                check=False,
                # A session's end may leave us in a folder that is gone since.
                cwd="/",
            ).returncode
        except subprocess.TimeoutExpired as exc:
            raise Failed(BROKE, f"stopped after {exc.timeout:.0f} s") from exc
        except OSError as exc:
            raise Failed(NO_PROGRAM, str(exc)) from exc
        out.seek(0)
        err.seek(0)
        return _Done(code, out.read(), err.read().decode("utf-8", "replace"))


def _why_not(home: send.Home, one: send.Listed) -> str | None:
    """Why a listed file cannot go after all, looked at just before its copy."""
    rel = one.path.partition("/")[2]
    path = home.path / rel
    if any(len(os.fsencode(part)) > LONGEST_NAME for part in rel.split("/")):
        return send.LONG_NAME
    if not os.path.lexists(path):
        return send.GONE
    if not send.inside(home.path, rel):
        return send.LINK
    return None if os.access(path, os.R_OK) else send.UNREADABLE


def pick(
    home: send.Home, files: Sequence[send.Listed]
) -> tuple[list[send.Listed], list[send.NotSent]]:
    """The files that can still go, and each that cannot, with why."""
    can: list[send.Listed] = []
    left: list[send.NotSent] = []
    for one in files:
        why = _why_not(home, one)
        if why is None:
            can.append(one)
        else:
            left.append(send.NotSent(one.path, why))
    return can, left


@dataclass(frozen=True)
class Server:
    """The server's drop folder, as a `send.Drop`. `scratch` is a folder of our own,
    for the list on its way and an empty folder to send."""

    target: SendTarget
    scratch: Path

    def _ssh(self) -> list[str]:
        """No ssh config is read: a shared connection named there would stay open. And
        no agent: the key named here is the only one offered."""
        target = self.target
        options = [
            "IdentitiesOnly=yes",
            "IdentityAgent=none",
            "BatchMode=yes",
            "StrictHostKeyChecking=yes",
            "ConnectTimeout=20",
            "ServerAliveInterval=15",
            "ServerAliveCountMax=4",
        ]
        if target.key_provider is not None:
            options.append(f"SecurityKeyProvider={target.key_provider}")
        port = [] if target.port is None else ["-p", str(target.port)]
        named = [word for one in options for word in ("-o", one)]
        return ["-F", "/dev/null", "-i", str(target.key), *port, *named]

    def receipt(self) -> bytes | None:
        """The server's last word on this machine's batches; None when it has none."""
        done = _run(["ssh", *self._ssh(), self.target.to, "receipt"])
        if done.code and "no receipt yet" in done.err:
            return None
        if done.code:
            raise _failed(done)
        try:
            send.as_rows(send.as_row(json.loads(done.out)).get("receipts"))
        except (ValueError, RecursionError) as exc:
            raise Failed(NO_RECEIPT, str(exc)) from exc
        return done.out

    def _rsync(self, options: Sequence[str], source: str, place: str, data: bytes = b"") -> _Done:
        shell = shlex.join([sys.executable, "-m", "cc_warehouse.ssh_relay", *self._ssh()])
        return _run(
            ["rsync", *options, "-e", shell, source, f"{self.target.to}:drop/{place}"], data
        )

    def copy(
        self, batch: str, homes: Mapping[str, send.Home], files: Sequence[send.Listed]
    ) -> list[send.NotSent]:
        if not files:
            return []
        empty = self.scratch / "empty"
        empty.mkdir(parents=True, exist_ok=True)
        # rsync makes only the last folder of a place, and each home needs files/ first.
        done = self._rsync(["-rt"], f"{empty.absolute()}/", f"{batch}/{send.FILES_DIR}/")
        if done.code:
            raise _failed(done)
        by_home: dict[str, list[send.Listed]] = {}
        for one in files:
            by_home.setdefault(one.path.partition("/")[0], []).append(one)
        left: list[send.NotSent] = []
        for name, its_files in by_home.items():
            left += self._copy_home(batch, homes[name], its_files)
        return left

    def _copy_home(
        self, batch: str, home: send.Home, files: Sequence[send.Listed]
    ) -> list[send.NotSent]:
        can, left = pick(home, files)
        if not can:
            return left
        names = b"".join(os.fsencode(one.path.partition("/")[2]) + b"\0" for one in can)
        done = self._rsync(
            ["-rt", "--from0", "--files-from=-"],
            f"{home.path.absolute()}/",
            f"{batch}/{send.FILES_DIR}/{home.name}/",
            names,
        )
        if done.code in SOME_NOT_SENT:
            # Those gone since come off the list. Any other stays on it, so the receipt
            # says it is missing: one bad file never stops the rest, nor hides.
            return [*left, *pick(home, can)[1]]
        if done.code:
            raise _failed(done)
        return left

    def finish(self, batch: str, data: bytes) -> None:
        path = self.scratch / send.LIST_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        store.atomic_write(path, data)
        done = self._rsync(["-t"], str(path.absolute()), f"{batch}/{send.LIST_FILE}")
        if done.code:
            raise _failed(done)
