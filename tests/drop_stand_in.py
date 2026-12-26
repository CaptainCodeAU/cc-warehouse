"""Stand-ins for `rsync` and `ssh`, for the tests of `ccw send` (#11540).

One script, run under both names from a folder at the front of PATH. `rsync` packs the
files it was asked for and starts the ssh command it was given, as the real one does.
`ssh` plays the server: it holds to the rules of the server's gate (one word, `receipt`,
or an rsync that only adds to one batch) and puts the files in a folder of the test.

What goes wrong is read from `faults` in that folder's parent, one per line:
    <call> <kind>     such as `2 away`; `*` for every call; calls count from 1
Every call is written to `calls`. Checked against the real rsync of a Mac and the real
gate by hand on 26 Dec 2026: the same words cross the wire, and the same exits come back.
"""

import io
import os
import re
import subprocess
import sys
import tarfile
import time
from pathlib import Path

WORLD = Path(os.environ.get("CCW_STAND_IN", "/nowhere"))
BOX = WORLD / "box"
BATCH = re.compile(r"^/?drop/(batch-[A-Za-z0-9-]{8,80})(/[A-Za-z0-9._/-]*)?$")
SSH_VALUES = {"-F", "-i", "-o", "-p", "-l"}
RSYNC_LONG = {"--dirs", "--ignore-existing"}


def refuse(why: str) -> int:
    print(f"ccw-drop-gate: refused: {why}", file=sys.stderr)
    return 1


def fault_for(call: int) -> str:
    try:
        rows = (WORLD / "faults").read_text().splitlines()
    except FileNotFoundError:
        return ""
    for row in rows:
        when, kind = row.split(maxsplit=1)
        if when in ("*", str(call)):
            return kind
    return ""


def ssh(args: list[str]) -> int:
    options: list[str] = []
    while args and args[0].startswith("-"):
        take = 2 if args[0] in SSH_VALUES else 1
        options.append(" ".join(args[:take]))
        args = args[take:]
    host, asked = args[0], " ".join(args[1:])
    with (WORLD / "calls").open("a") as log:
        log.write("\t".join([host, asked, *options]) + "\n")
    call = len((WORLD / "calls").read_text().splitlines())
    fault = fault_for(call)
    if fault == "away":
        print(f"ssh: connect to host {host} port 22: Operation timed out", file=sys.stderr)
        return 255
    if fault == "hang":
        time.sleep(60)
    if fault.startswith("run "):
        subprocess.run(["/bin/sh", "-c", fault[4:]], check=True)
    if asked == "receipt":
        if fault == "noise":
            print("Welcome to the box")
            return 0
        try:
            sys.stdout.write((BOX / "receipt.json").read_text())
        except FileNotFoundError:
            return refuse("no receipt yet")
        return 0
    return gate(asked, fault, sys.stdin.buffer.read())


def gate(asked: str, fault: str, data: bytes) -> int:
    if fault == "refuse":
        return refuse("a batch that was already taken")
    if not re.fullmatch(r"[A-Za-z0-9 ._/=,-]*", asked) or len(asked) > 1000:
        return refuse("a character that is not allowed")
    words = asked.split()
    if words[:2] != ["rsync", "--server"] or words[-2] != ".":
        return refuse("not an rsync that sends")
    for word in words[2:-2]:
        if word.startswith("--") and word not in RSYNC_LONG:
            print("rrsync error: invalid rsync-command syntax or options", file=sys.stderr)
            return 1
    found = BATCH.match(words[-1])
    if found is None or ".." in words[-1].split("/"):
        return refuse("a place that is not one batch folder")
    batch = BOX / "drop" / found.group(1)
    batch.mkdir(exist_ok=True)
    target = BOX / words[-1]
    folder = words[-1].endswith("/")
    if not (target.parent if folder else target).parent.is_dir():
        print("rsync: mkdir failed: No such file or directory (2)", file=sys.stderr)
        return 11
    if folder:
        target.mkdir(exist_ok=True)
    if fault == "full":
        print("rsync: write failed: No space left on device (28)", file=sys.stderr)
        return 11
    if fault == "part":
        return 23
    with tarfile.open(fileobj=io.BytesIO(data)) as pack:
        for index, member in enumerate(pack.getmembers()):
            if fault == "cut" and index:
                return 12
            body = pack.extractfile(member)
            if body is None:
                continue
            put = target / member.name if folder else target
            put.parent.mkdir(parents=True, exist_ok=True)
            if not put.exists():
                put.write_bytes(body.read())
                os.utime(put, (member.mtime, member.mtime))
    return 12 if fault == "cut" else 0


def rsync(args: list[str]) -> int:
    shell, relative = "", False
    places: list[str] = []
    while args:
        one = args.pop(0)
        if one == "-e":
            shell = args.pop(0)
        elif one == "--files-from=-":
            relative = True
        elif not one.startswith("-"):
            places.append(one)
        elif one not in ("-rt", "-t", "--from0"):
            print(f"rsync: unrecognized option `{one}'", file=sys.stderr)
            return 1
    source, (host, _, target) = places[0], places[1].partition(":")
    out = io.BytesIO()
    missing = False
    with tarfile.open(fileobj=out, mode="w") as pack:
        if relative:
            for name in filter(None, sys.stdin.buffer.read().split(b"\0")):
                path = os.path.join(source, os.fsdecode(name))
                try:
                    pack.add(path, os.fsdecode(name), recursive=False)
                except OSError as exc:
                    print(f"rsync: error: {exc}", file=sys.stderr)
                    missing = True
        elif not source.endswith("/"):
            pack.add(source, os.path.basename(source))
    flags = ["-r", "-t", "--relative", "--dirs"] if relative else ["-t"]
    if source.endswith("/") and not relative:
        flags = ["-r", "-t", "--dirs"]
    done = subprocess.run(
        [*shell.split(), host, "rsync", "--server", *flags, ".", target], input=out.getvalue()
    )
    return done.returncode or (23 if missing else 0)


if __name__ == "__main__":
    name = Path(sys.argv[0]).name
    sys.exit((ssh if name == "ssh" else rsync)(sys.argv[1:]))
