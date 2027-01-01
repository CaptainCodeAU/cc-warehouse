"""The machine's side of a question to the server (#11540, stage 3).

ssh carries one fixed word, `ask`. The question goes on standard input, and the answer is
read to its end and checked before any of it is shown. What goes wrong is said in one
plain line; the detail, which may name a host, goes to this machine's log only.
"""

import os
import subprocess
import sys
import tempfile
import threading
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import cc_warehouse
from cc_warehouse import menu, notify, search, transport
from cc_warehouse.config import Config

# The server gives up first, and says so.
WAIT_SECONDS = menu.SECONDS + 30.0
WRONG_USE, NO_ANSWER = 2, 3

AWAY = "the server did not answer"
SHUT_OUT = "the server did not let this machine in"
OTHER_HOST = "the machine that answered is not the server this one knows"
TURNED_AWAY = "the server refused to take a question; try again in a minute"
NOT_WHOLE = (
    "what came back is not a whole answer; try again, and if it stays, check that the"
    " server has the same ccw as this machine"
)
TOO_LONG = "the answer is too long; ask for less"
TOO_LATE = "the server took too long; try again, or ask for less"
NO_PROGRAM = "ssh could not be started"
NO_ZONE = "this machine's time zone has no name; set TZ, such as TZ=UTC"
SEARCH_INSTEAD = (
    "The index is on the server, so this works only where the server can be reached."
    " This machine's own sessions are still in ~/.claude/projects"
)

# Characters that change the order of what is shown, so a line reads as another.
_TURNING = frozenset("\u200e\u200f\u061c\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")


class Failed(Exception):
    """No answer. `said` is plain words; `detail` is for this machine's log only."""

    def __init__(self, said: str, detail: str = "") -> None:
        super().__init__(said)
        self.said = said
        self.detail = detail


@dataclass(frozen=True)
class Said:
    code: int
    out: str
    err: str
    version: str
    data: dict[str, object] | None = None


def zone() -> str | None:
    """This machine's time zone by name, or None when it cannot be told."""
    named = os.environ.get("TZ")
    if named:
        named = named.removeprefix(":")
        return named if menu.is_zone(named) else None
    place = Path("/etc/localtime")
    if not os.path.lexists(place):
        return "UTC"
    name = str(place.resolve()).rpartition("zoneinfo/")[2]
    return name if menu.is_zone(name) else None


def question(word: str, args: Sequence[str]) -> menu.Question:
    """What was typed after the verb, as a question. Raises `menu.Refused`."""
    item = menu.MENU[word]
    words: list[str] = []
    options: dict[str, str | bool] = {}
    left = list(args)
    while left:
        one = left.pop(0)
        name, equals, value = one.removeprefix("--").partition("=")
        if not one.startswith("--"):
            words.append(one)
        elif name == "config":
            # Read on this machine already, and never the server's business.
            if not equals and left:
                left.pop(0)
        elif name not in item.values:
            options[one.removeprefix("--")] = True
        elif equals or left:
            options.setdefault(name, value if equals else left.pop(0))
        else:
            raise menu.Refused(f"--{name} needs a value")
    here = zone()
    if here is None:
        raise menu.Refused(NO_ZONE)
    # The server reads it the same way, so what it would refuse never leaves.
    return menu.read(menu.write(menu.Question(word, tuple(words), options, here)))


def _call(command: Sequence[str], data: bytes) -> tuple[int, bytes, str, bool]:
    """The exit, what came back (at most one byte over the limit), the last of what was
    said on stderr, and whether the time ran out."""
    late = threading.Event()
    with tempfile.TemporaryFile() as asked, tempfile.TemporaryFile() as err:
        asked.write(data)
        asked.seek(0)
        try:
            child = subprocess.Popen(
                command, stdin=asked, stdout=subprocess.PIPE, stderr=err, cwd="/"
            )
        except OSError as exc:
            raise Failed(NO_PROGRAM, str(exc)) from exc

        def stop() -> None:
            late.set()
            child.kill()

        clock = threading.Timer(WAIT_SECONDS, stop)
        clock.daemon = True
        clock.start()
        with child:
            assert child.stdout is not None
            try:
                out = child.stdout.read(menu.ANSWER_LIMIT + 1)
            finally:
                if child.stdout.read(1):
                    child.kill()
            code = child.wait()
        clock.cancel()
        err.seek(0)
        return code, out, err.read(2000).decode("utf-8", "replace").strip(), late.is_set()


def _why(code: int, out: bytes, err: str) -> str:
    if code == 255:
        if "Host key verification failed" in err:
            return OTHER_HOST
        if "Permission denied" in err:
            return SHUT_OUT
        return NOT_WHOLE if out else AWAY
    return TURNED_AWAY if "refused: " in err else NOT_WHOLE


def _read(out: bytes) -> Said | None:
    """A whole answer, or None. Raises `Failed` for an answer that says no."""
    row = menu.one_row(out) if out.endswith(b"\n") else None
    if row is None or type(row.get("answer")) is not int:
        return None
    version = row.get("ccw")
    version = version if isinstance(version, str) else "unknown"
    if row["answer"] != menu.FORM:
        raise Failed(
            f"the server has another version of ccw ({version}), and its answer cannot be"
            " read here; put the same ccw on both machines"
        )
    refused, code, said, err = (row.get(name) for name in ("refused", "exit", "out", "err"))
    if isinstance(refused, str):
        raise Failed(f"the server says: {refused}")
    if type(code) is not int or not isinstance(said, str) or not isinstance(err, str):
        return None
    data = row.get("data")
    as_row = cast("dict[str, object]", data) if isinstance(data, dict) else None
    return Said(code, said, err, version, as_row)


def ask(config: Config, asked: menu.Question) -> Said:
    """The server's answer, whole, or `Failed`."""
    if config.ask is None:
        raise Failed("no [ask] table names a server")
    command = ["ssh", *transport.ssh_options(config.ask), config.ask.to, "ask"]
    code, out, err, late = _call(command, menu.write(asked))
    if len(out) > menu.ANSWER_LIMIT:
        raise Failed(TOO_LONG)
    # Whole is whole, even when the line dropped just after.
    if (said := _read(out)) is not None:
        return said
    if late:
        raise Failed(TOO_LATE, f"stopped after {WAIT_SECONDS:.0f} s")
    raise Failed(_why(code, out, err), f"exit {code}: {err}")


def clean(text: str) -> str:
    """`text` with each character that could drive a terminal shown, not sent."""
    return "".join(
        one
        if one in "\n\t" or (unicodedata.category(one) not in ("Cc", "Cs") and one not in _TURNING)
        else f"\\x{ord(one):02x}"
        if ord(one) < 256
        else f"\\u{ord(one):04x}"
        for one in text
    )


def _log(config: Config, word: str, failed: Failed) -> None:
    notify.append_log(
        config,
        {
            "at": datetime.now(UTC).isoformat(),
            "status": "ask-failed",
            "session": None,
            "project": None,
            "message": f"ask {word}: {failed.said} ({failed.detail or 'no detail'})",
            "elapsed_ms": None,
        },
    )


def stopped(config: Config) -> bool:
    """Whether a wrong `[ask]` table stops the verb; says so. It never falls back to what
    this machine holds, which would look right and be old."""
    if config.ask_problem is None:
        return False
    print(f"Error: {config.ask_problem} (so the server cannot be asked)", file=sys.stderr)
    return True


def tell(config: Config, word: str, failed: Failed) -> str:
    """Log a failure, and give it back as one line to show."""
    _log(config, word, failed)
    return clean(failed.said).replace("\n", " ")


def note_version(said: Said) -> None:
    mine = cc_warehouse.__version__
    if said.version != mine:
        line = f"note: the server runs ccw {said.version}, this machine {mine}"
        print(clean(line), file=sys.stderr)


def show(config: Config, word: str) -> int:
    """Ask a question that has no words, and print the answer as the verb would have."""
    if stopped(config):
        return WRONG_USE
    try:
        said = ask(config, question(word, ()))
    except menu.Refused as exc:
        print(f"Error: {exc.said}", file=sys.stderr)
        return WRONG_USE
    except Failed as exc:
        print(f"Error: {tell(config, word, exc)}", file=sys.stderr)
        return NO_ANSWER
    note_version(said)
    sys.stdout.write(clean(said.out))
    sys.stderr.write(clean(said.err))
    return said.code


# --- search: the server's half and this machine's --------------------------------------


def _pairs(raw: object) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for one in cast("list[object]", raw) if isinstance(raw, list) else []:
        match one:
            case [str() as name, str() as text]:
                found.append((name, text))
            case _:
                raise Failed(NOT_WHOLE, "a note of another form")
    return found


def _found(data: dict[str, object] | None, machine: str | None) -> search.Found:
    """The server's results, every part checked, under this machine's name for it."""
    data = data or {}
    raw, total, labels = data.get("rows"), data.get("total"), data.get("labels")
    left_out = data.get("left_out", 0)
    if not isinstance(raw, list) or type(total) is not int or not isinstance(labels, list):
        raise Failed(NOT_WHOLE, "results of another form")
    rows: list[search.Row] = []
    for one in cast("list[object]", raw):
        match one:
            case [float() | int() as rank, str() as name, str() as text, str() as snippet]:
                shown = clean(machine or name), clean(text), clean(snippet)
                rows.append(search.Row(float(rank), *shown))
            case _:
                raise Failed(NOT_WHOLE, "a result of another form")
    return search.Found(
        tuple(rows),
        total,
        tuple(clean(str(one)) for one in cast("list[object]", labels)),
        tuple((clean(machine or name), clean(text)) for name, text in _pairs(data.get("notes"))),
        left_out if type(left_out) is int else 0,
    )


def _joined(halves: Sequence[search.Found], limit: int) -> search.Found:
    """One list, best first. The ranks come from two indexes, so across them the order is
    close and not exact."""
    rows = sorted((row for half in halves for row in half.rows), key=lambda row: row.rank)
    return search.Found(
        tuple(rows[:limit]),
        sum(half.total for half in halves),
        tuple(sorted({label for half in halves for label in half.labels})),
        tuple(note for half in halves for note in half.notes),
        sum(half.left_out for half in halves),
    )


def _search_there(config: Config, asked: menu.Question) -> tuple[int, search.Found | None]:
    said = ask(config, asked)
    note_version(said)
    if said.code:
        sys.stderr.write(clean(said.err))
        return said.code, None
    return 0, _found(said.data, config.ask_machine)


def search_both(
    config: Config, query: search.Query, args: Sequence[str]
) -> tuple[int, search.Found | None]:
    """The exit code and the results: the server's for its own archive, this index's for
    the other machines'. A half that cannot answer is named, and the code is then not 0."""
    if stopped(config):
        return WRONG_USE, None
    mine = config.ask_machine
    others = [one.machine for one in config.search_roots if one.machine != mine]
    there = mine is None or query.machine in (None, mine)
    here = bool(others) and query.machine != mine
    halves: list[search.Found] = []
    missing: list[str] = []
    try:
        asked = question("search", args)
        if mine is not None:
            # The server has its own name for itself.
            left = {name: value for name, value in asked.options.items() if name != "machine"}
            asked = replace(asked, options=left)
    except menu.Refused as exc:
        print(f"Error: {exc.said}", file=sys.stderr)
        return WRONG_USE, None
    if here:
        try:
            halves.append(search.look(config, replace(query, without=mine)))
        except (search.NoIndex, search.Busy) as exc:
            missing.append(f"{', '.join(others)}: {exc}")
        except search.SearchError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return WRONG_USE, None
    if there:
        try:
            code, found = _search_there(config, asked)
        except Failed as exc:
            line = tell(config, "search", exc)
            if exc.said == AWAY:
                line += f". {SEARCH_INSTEAD}"
            missing.append(f"{mine}: {line}" if here else line)
        else:
            if found is None:
                return code, None
            halves.append(found)
    for line in missing:
        print(f"search: MISSING {line}" if here else f"Error: {line}", file=sys.stderr)
    return NO_ANSWER if missing else 0, _joined(halves, query.limit) if halves else None
