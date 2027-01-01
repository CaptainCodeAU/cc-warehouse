"""A stand-in for `ssh`, for the tests of the verbs that ask the server (#11540).

It plays the server's gate, which knows one word, `ask`, and then runs the real
`ccw answer` as the server: with the environment in `server-env.json` and nothing of
the asker's. What goes wrong is read from `fault`; each call is written to `calls`.
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

WORLD = Path(os.environ.get("CCW_STAND_IN", "/nowhere"))
SSH_VALUES = {"-F", "-i", "-o", "-p", "-l"}
SAID = {
    "away": (255, b"", b"ssh: connect to host box.example port 22: Operation timed out"),
    "shut-out": (255, b"", b"ask@box.example: Permission denied (publickey)."),
    "other-host": (255, b"", b"Host key verification failed."),
    "gate": (1, b"", b"ccw-ask-gate: refused: too many at once"),
    "noise": (0, b"Welcome to the box\n", b""),
    "old": (2, b"", b"Error: unknown verb 'answer'"),
    "nothing": (0, b"", b""),
}


def main(args: list[str]) -> int:
    options: list[str] = []
    while args and args[0].startswith("-"):
        take = 2 if args[0] in SSH_VALUES else 1
        options.append(" ".join(args[:take]))
        args = args[take:]
    question = sys.stdin.buffer.read()
    with (WORLD / "calls").open("a") as log:
        log.write(json.dumps([args[0], args[1:], options, question.decode()]) + "\n")
    try:
        fault = (WORLD / "fault").read_text()
    except FileNotFoundError:
        fault = ""
    if fault in SAID:
        code, out, err = SAID[fault]
        sys.stdout.buffer.write(out)
        sys.stderr.buffer.write(err)
        return code
    if fault == "hang":
        time.sleep(60)
    if fault == "flood":
        try:
            while True:
                sys.stdout.buffer.write(b"x" * 65536)
        except BrokenPipeError:
            os._exit(1)
    if fault.startswith("say "):
        sys.stdout.write(fault[4:])
        return 0
    if args[1:] != ["ask"]:
        print("ccw-ask-gate: refused: only ask", file=sys.stderr)
        return 1
    env = json.loads((WORLD / "server-env.json").read_text())
    done = subprocess.run(
        [sys.executable, "-m", "cc_warehouse", "answer"],
        input=question,
        capture_output=True,
        env=env,
        cwd="/",
    )
    sys.stderr.buffer.write(done.stderr)
    if fault == "cut":
        sys.stdout.buffer.write(done.stdout[: len(done.stdout) // 2])
        return 255
    if fault == "cut-end":
        sys.stdout.buffer.write(done.stdout[:-1])
        return 0
    sys.stdout.buffer.write(done.stdout)
    return 255 if fault == "drop-after" else done.returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
