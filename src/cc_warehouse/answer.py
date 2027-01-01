"""`ccw answer`, the server's side of `ask.py` (#11540, stage 3): one question on standard
input, one answer on standard output.

The login that runs it may read and not write. Nothing here writes a file or a log line:
the question holds words nobody else should read. An answer is one JSON object on one
line, and the line's end is how the asker knows that it is whole.
"""

import contextlib
import io
import json
import os
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Generator, Mapping, Sequence
from dataclasses import dataclass
from typing import cast

import cc_warehouse
from cc_warehouse import menu

BUSY_SAID = "it is busy with its nightly run; try again in a few minutes"


@dataclass(frozen=True)
class Ran:
    """How a verb ended: its exit code, and its answer when that is not text."""

    code: int
    data: dict[str, object] | None = None


Runner = Callable[[Sequence[str]], Ran]


def _reply(
    *,
    refused: str | None = None,
    code: int | None = None,
    out: str = "",
    err: str = "",
    data: dict[str, object] | None = None,
) -> bytes:
    row = {
        "answer": menu.FORM,
        "ccw": cc_warehouse.__version__,
        "refused": refused,
        "exit": code,
        "out": out,
        "err": err,
        "data": data,
    }
    return json.dumps(row).encode() + b"\n"


@contextlib.contextmanager
def _in_zone(name: str) -> Generator[None]:
    before = os.environ.get("TZ")
    os.environ["TZ"] = name
    time.tzset()
    try:
        yield
    finally:
        if before is None:
            del os.environ["TZ"]
        else:
            os.environ["TZ"] = before
        time.tzset()


def _fitting(ran: Ran, out: str, err: str) -> bytes | None:
    """The answer, within the limit. Rows that do not fit are left out from the end, and
    counted; None when what is left still does not fit."""
    reply = _reply(code=ran.code, out=out, err=err, data=ran.data)
    over = len(reply) - menu.ANSWER_LIMIT
    if over <= 0:
        return reply
    rows = ran.data.get("rows") if ran.data is not None else None
    if ran.data is None or not isinstance(rows, list):
        return None
    kept = list(cast("list[object]", rows))
    # 2 is for the comma and space between rows, and 100 for the count added below.
    over += 100
    while kept and over > 0:
        over -= len(json.dumps(kept.pop())) + 2
    data = {**ran.data, "rows": kept, "left_out": len(cast("list[object]", rows)) - len(kept)}
    reply = _reply(code=ran.code, out=out, err=err, data=data)
    return reply if len(reply) <= menu.ANSWER_LIMIT else None


def serve(runners: Mapping[str, Runner], data: bytes) -> tuple[int, bytes]:
    """The answer to the question in `data`, and how it went. `runners` are the verbs."""
    out, err = io.StringIO(), io.StringIO()
    try:
        question = menu.read(data)
        with (
            _in_zone(question.zone),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            ran = runners[question.word](question.args())
        reply = _fitting(ran, out.getvalue(), err.getvalue())
        if reply is None:
            raise menu.Refused("the answer is too long; ask for less")
    except menu.Refused as exc:
        return exc.kind, _reply(refused=exc.said)
    except MemoryError:
        return menu.MEMORY, _reply(refused="it ran out of memory; ask for less")
    except Exception as exc:  # noqa: BLE001 - its text may repeat the question
        if isinstance(exc, sqlite3.OperationalError) and (
            "locked" in str(exc) or "busy" in str(exc)
        ):
            return menu.BUSY, _reply(refused=BUSY_SAID)
        return menu.CRASH, _reply(refused=f"its ccw failed ({type(exc).__name__})")
    return menu.ANSWERED, reply


def run(runners: Mapping[str, Runner], seconds: float = menu.SECONDS) -> int:
    """Read, answer, and stop after `seconds` whatever a verb is doing. The exit code is
    the kind of end, for the log of whoever runs this: never the words."""
    # Kept apart from `sys.stdout`, which a running verb has redirected.
    out = sys.stdout.buffer
    said = threading.Lock()

    def late() -> None:
        # A search inside SQLite cannot be stopped from here, so the process ends.
        if said.acquire(blocking=False):
            out.write(_reply(refused="it took too long; ask for less"))
            out.flush()
            os._exit(menu.LATE)

    clock = threading.Timer(seconds, late)
    clock.daemon = True
    clock.start()
    kind, reply = serve(runners, sys.stdin.buffer.read(menu.QUESTION_LIMIT + 1))
    if said.acquire(blocking=False):
        clock.cancel()
        out.write(reply)
        out.flush()
        return kind
    clock.join()
    return menu.LATE
