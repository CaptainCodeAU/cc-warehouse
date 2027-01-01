"""`ccw send`: send, ask, and say one of three things (#11540, stage 2).

YES, NO or CANNOT TELL. Only the server's receipt makes a yes, and a yes covers every
batch still waiting, not only the last run's. Off until `[send]` names a server; the
capture hook and the sweep never wait for any of this.

Three small files in the warehouse folder hold what a machine tells about it, and none
of them matters to what is sent: the state, and the two marks a session's end uses.
"""

import json
import re
import secrets
import sys
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from cc_warehouse import intake, notify, send, store, sweep, transport
from cc_warehouse.config import Config

YES, NO, OFF, CANNOT_TELL = 0, 1, 2, 3

STATE_FILE = "send-state.json"
WANTED_FILE = "send-wanted.json"
SERVED_FILE = "send-served.json"
SCRATCH_DIR = "send-out"

SILENT_LIMIT = 36 * 3600.0
# A machine with no try for this long was off: it is given `SILENT_LIMIT` from its return.
OFF_LIMIT = 26 * 3600.0
# Tries for this long after the last yes, and none of them one: that is not a machine
# that was off. Between a daily send and the next, session ends try for less than this.
TRIED_LIMIT = 20 * 3600.0
# A session untouched for this long has ended, so a send should have started.
IDLE_LIMIT = 2 * 3600.0
# How far another clock, or this one put right, may be ahead and still be believed.
AHEAD_LIMIT = 300.0
WAIT_MINUTES = 30
ASK_EVERY = 30.0
# How long a session's end waits for others, so that many at once make one send.
GATHER_SECONDS = 20.0
LOCK_WAIT = 3600.0
# Held by the one process that sends for every session that ends meanwhile.
ENDS_LOCK = "send-ends"
# A run that only takes in its receipt holds the lock for a moment. A real send holds it
# for longer, and looks for the marks itself.
ENDS_WAIT = 60.0
NAMES_SHOWN = 20
# The whole list, when a NO has more names than it shows.
NAMES_FILE = "send-not-held.txt"

NO_HOME = "a folder with no home to send"
# What was left out for one of these was not looked at, so there is no yes.
_NEVER_A_YES = frozenset({send.UNREADABLE, NO_HOME})
_HOME_NAME = re.compile(r"[A-Za-z0-9._-]+")


def pause(seconds: float) -> None:
    time.sleep(seconds)


def clock() -> float:
    return time.monotonic()


def is_quiet(config: Config) -> bool:
    return config.send is not None and config.send.quiet_at(datetime.now().time())


def problem(config: Config) -> str | None:
    """Why sending is stopped, or None. A config file that cannot be read says nothing
    about `[send]`; where a send was tried before, that is a stop and not "off"."""
    if config.send_problem is None and config.files_unread and config.send is None:
        return "a config file cannot be read" if (config.root / STATE_FILE).exists() else None
    return config.send_problem


def is_off(config: Config) -> bool:
    return config.send is None and problem(config) is None


def homes(config: Config) -> tuple[list[send.Home], list[send.NotSent]]:
    """The Claude homes ccw reads: the usual one, and the home of each `extra_sources`
    folder. One that cannot be sent is named, never passed over."""
    found = [send.Home(".claude", Path.home() / ".claude")]
    left: list[send.NotSent] = []
    for source in config.extra_sources:
        home = source.parent
        projects = source.name == send.PROJECTS_DIR
        if projects and any(home == one.path for one in found):
            continue
        taken = any(home.name == one.name for one in found)
        if not projects or taken or not _HOME_NAME.fullmatch(home.name):
            left.append(send.NotSent(str(source), NO_HOME))
        else:
            found.append(send.Home(home.name, home))
    return found, left


# --- the state -------------------------------------------------------------------------


@dataclass(frozen=True)
class State:
    """Times are seconds. Never a path, a host or a file's name."""

    last_try: float | None = None
    last_yes: float | None = None
    last_full_yes: float | None = None
    # A full send went out whole; the next yes, of any send, is a yes to it.
    full_sent: bool = False
    # The first try since the server last confirmed anything.
    silent_since: float | None = None
    alerted: bool = False
    not_held: int = 0
    # When the files were listed that the last yes is about.
    yes_from: float | None = None
    # When this machine came back after it was off, until the next yes.
    back_since: float | None = None


def read_state(root: Path) -> State:
    """The state, or an empty one when it is missing or damaged."""
    try:
        row = send.as_row(json.loads((root / STATE_FILE).read_bytes()))
    except (OSError, ValueError, RecursionError):
        return State()

    def moment(name: str) -> float | None:
        value = row.get(name)
        return float(value) if isinstance(value, int | float) else None

    not_held = row.get("not_held")
    return State(
        last_try=moment("last_try"),
        last_yes=moment("last_yes"),
        last_full_yes=moment("last_full_yes"),
        full_sent=row.get("full_sent") is True,
        silent_since=moment("silent_since"),
        alerted=row.get("alerted") is True,
        not_held=not_held if isinstance(not_held, int) else 0,
        yes_from=moment("yes_from"),
        back_since=moment("back_since"),
    )


# --- one run ---------------------------------------------------------------------------


@dataclass
class _Run:
    """What one run learned."""

    full: bool
    # What stopped it, in plain words, and the detail for this machine's log.
    stopped: str = ""
    detail: str = ""
    waiting: dict[str, str] = field(default_factory=dict[str, str])
    answers: dict[str, dict[str, object]] = field(default_factory=dict[str, dict[str, object]])
    not_sent: list[send.NotSent] = field(default_factory=list[send.NotSent])
    heard: bool = False
    login_refused: bool = False
    batches: list[str] = field(default_factory=list[str])
    sent: bool = False
    listed_at: float | None = None

    def hear(self, receipt: bytes | None, waiting: Mapping[str, str]) -> None:
        """Take in the receipts of batches that wait. Only one about exactly the list
        that was sent says anything."""
        rows: list[object] = []
        if receipt is not None:
            rows = send.as_rows(send.as_row(json.loads(receipt)).get("receipts"))
        for value in rows:
            try:
                row = send.as_row(value)
            except ValueError:
                continue
            batch = str(row.get("batch"))
            if batch not in waiting or row.get("list_sha256") != waiting[batch]:
                continue
            self.answers[batch] = row
            self.heard = True
            if any(one.get("state") == intake.LOGIN_FILE for one in _files(row)):
                self.login_refused = True


def _files(receipt: Mapping[str, object]) -> list[dict[str, object]]:
    try:
        return [send.as_row(one) for one in send.as_rows(receipt.get("files"))]
    except ValueError:
        return []


def _bytes_of(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError:
        return b""


def _send(config: Config, server: transport.Server, run: _Run, lock_wait: float) -> None:
    """Ask for the old receipts, then send, and once more for each session that ended
    meanwhile: its own send found this one running, and left its mark."""
    receipt = server.receipt()
    run.hear(receipt, send.waiting(config.root))
    found, left = homes(config)
    full = run.full
    while True:
        # Noted before the list is made, so an end after it is seen to be new.
        wanted = _bytes_of(config.root / WANTED_FILE)
        run.listed_at = send.now()
        sent = send.send(
            found,
            server,
            config.root,
            receipt=receipt,
            full=full,
            max_bytes=send.MAX_BATCH_BYTES,
            max_files=send.MAX_BATCH_FILES,
            wait_seconds=lock_wait,
            go_on=lambda: run.full or not is_quiet(config),
        )
        run.not_sent = [*left, *sent.not_sent]
        run.batches += sent.batches
        run.sent = True
        store.atomic_write(config.root / SERVED_FILE, wanted)
        if _bytes_of(config.root / WANTED_FILE) == wanted:
            return
        receipt, full = None, False


def _ask(config: Config, server: transport.Server, run: _Run, wait_seconds: float) -> None:
    """Ask until every batch that waits has its receipt, or the time is over. The lock
    is free meanwhile, and a server that is away for a moment is asked again."""
    # A batch of this run that the note does not know can have no yes.
    run.waiting = {**dict.fromkeys(run.batches, ""), **send.waiting(config.root)}
    until = clock() + wait_seconds
    while True:
        try:
            receipt = server.receipt()
            run.hear(receipt, run.waiting)
            run.stopped = run.detail = ""
            if receipt is not None and run.waiting.keys() & run.answers.keys():
                send.settle(config.root, receipt)
        except transport.Failed as exc:
            run.stopped, run.detail = exc.said, exc.detail
        if run.waiting.keys() <= run.answers.keys() or clock() >= until:
            return
        pause(ASK_EVERY)


def _attempt(
    config: Config, *, full: bool, wait_seconds: float | None, lock_wait: float
) -> _Run:
    """One try, from the first question to the last. Raises Busy, and nothing else that
    a network, a server or a disk can cause."""
    run = _Run(full)
    if config.send is None:
        run.stopped = problem(config) or "sending is off"
        return run
    server = transport.Server(config.send, config.root / SCRATCH_DIR)
    try:
        _send(config, server, run, lock_wait)
        if wait_seconds is not None:
            _ask(config, server, run, wait_seconds)
    except transport.Failed as exc:
        run.stopped, run.detail = exc.said, exc.detail
    except send.CutShort as exc:
        run.stopped, run.detail = "not now: the quiet time began before the end", str(exc)
    except (OSError, ValueError) as exc:
        run.stopped, run.detail = "something on this machine failed", repr(exc)
    return run


# --- the answer ------------------------------------------------------------------------


@dataclass(frozen=True)
class Answer:
    code: int
    lines: tuple[str, ...]
    names: tuple[str, ...] = ()


def _count(number: int, word: str) -> str:
    return f"{number:,} {word}" + ("" if number == 1 else "s")


def _left_out(not_sent: Sequence[send.NotSent]) -> list[str]:
    counts: Counter[str] = Counter()
    for one in not_sent:
        counts[one.why] += one.count
    if not counts:
        return []
    return ["Left out: " + ", ".join(f"{n:,} {why}" for why, n in sorted(counts.items())) + "."]


def _answer(run: _Run, not_held: Mapping[str, str]) -> Answer:
    """The answer. `not_held` is what the note knows to be missing, from any send."""
    rows = [run.answers[batch] for batch in run.waiting if batch in run.answers]
    said = {
        str(row.get("path")): str(row.get("state"))
        for receipt in rows
        for row in _files(receipt)
        if row.get("held") is not True
    }
    missing = [f"{path}: {why}" for path, why in {**not_held, **said}.items()]
    unusable = [f"{row.get('batch')}: {row['error']}" for row in rows if row.get("error")]
    unread = [f"{one.path}: {one.why}" for one in run.not_sent if one.why in _NEVER_A_YES]
    left = _left_out(run.not_sent)
    if missing or unusable or unread:
        parts: list[str] = []
        if missing:
            is_not = "is" if len(missing) == 1 else "are"
            parts.append(f"{_count(len(missing), 'file')} {is_not} not held.")
        if unusable:
            parts.append(f"{_count(len(unusable), 'list')} could not be used by the server.")
        if unread:
            parts.append(f"{_count(len(unread), 'place')} could not be read here.")
        names = (*unread, *unusable, *missing)
        shown = [f"  {name}" for name in names[:NAMES_SHOWN]]
        if len(names) > NAMES_SHOWN:
            shown.append(f"  and {len(names) - NAMES_SHOWN:,} more, all in {NAMES_FILE}")
        return Answer(NO, ("NO. " + " ".join(parts), *shown, *left), names)
    silent = len(run.waiting.keys() - run.answers.keys())
    if run.stopped or not run.sent or silent:
        why = run.stopped or f"no receipt yet for {silent} of {len(run.waiting)} batches"
        return Answer(CANNOT_TELL, (f"CANNOT TELL. {why}. Treat it as a no.", *left))
    listed = sum(n for row in rows if isinstance(n := row.get("listed"), int))
    kinds = Counter(
        str(row.get("state")) for receipt in rows for row in _files(receipt)
    )
    says = "everything from this machine" if run.full else "every file that was sent"
    held = f"On the list: {_count(listed, 'file')}."
    rest = [f"{n:,} {kind}" for kind, n in sorted(kinds.items())]
    if rest:
        held += " Not exact copies: " + "; ".join(rest) + "."
    return Answer(YES, (f"YES. The server holds {says}.", held, *left))


# --- telling ---------------------------------------------------------------------------


def _alert(config: Config, message: str) -> None:
    """One alert, on the desktop and to the webhooks: fixed words, no place named."""
    notify.alert(config, "ccw send", message)
    notify.report(config, notify.NotifyEvent("error", None, None, message, None))


def _record(config: Config, run: _Run, code: int, not_held: int) -> None:
    """Keep what this try came to, log why it failed, and alert when it is time."""
    at = send.now()
    before = read_state(config.root)
    if run.stopped:
        notify.append_log(
            config,
            {
                "at": datetime.now(UTC).isoformat(),
                "status": "send-failed",
                "session": None,
                "project": None,
                "message": f"send: {run.stopped} ({run.detail})",
                "elapsed_ms": None,
            },
        )
    since = None if run.heard else before.silent_since or at
    # A machine that was off for days heard nothing either: its silence starts anew.
    if since is not None and before.last_try is not None and at - before.last_try >= SILENT_LIMIT:
        since = at
    back = before.back_since
    if back is None and before.last_try is not None and at - before.last_try >= OFF_LIMIT:
        back = at
    tell = since is not None and at - since >= SILENT_LIMIT and not before.alerted
    full_sent = before.full_sent or (run.full and run.sent)
    if tell:
        _alert(config, "The server has confirmed nothing for 36 hours.")
    if run.login_refused:
        _alert(config, "The server refused a file with a login file's name.")
    after = State(
        last_try=at,
        last_yes=at if code == YES else before.last_yes,
        last_full_yes=at if code == YES and full_sent else before.last_full_yes,
        full_sent=full_sent and code != YES,
        silent_since=since,
        alerted=not run.heard and (before.alerted or tell),
        not_held=not_held if run.heard else before.not_held,
        yes_from=run.listed_at if code == YES else before.yes_from,
        back_since=None if code == YES else back,
    )
    try:
        store.atomic_write(config.root / STATE_FILE, json.dumps(asdict(after)).encode("ascii"))
    except OSError as exc:
        print(f"send: its state could not be saved: {exc}", file=sys.stderr)


def _hours(seconds: float) -> str:
    return f"{max(0, round(seconds / 3600))} h"


def doctor_line(config: Config) -> tuple[bool, str] | None:
    """What `ccw doctor` says about sending; None when it is off."""
    if (why := problem(config)) is not None:
        return False, f"sending is stopped: {why}"
    if config.send is None:
        return None
    state = read_state(config.root)
    at = send.now()
    silent = 0.0 if state.silent_since is None else at - state.silent_since
    ago = None if state.last_yes is None else _hours(at - state.last_yes)
    parts = ["no yes yet" if ago is None else f"last yes {ago} ago"]
    if state.silent_since is not None:
        parts.append(f"nothing confirmed for {_hours(silent)}")
    if state.not_held:
        parts.append(f"{_count(state.not_held, 'file')} not held at the last answer")
    if state.last_full_yes is None:
        parts.append("a session's end sends nothing until one `ccw send --all` has had a yes")
    return silent < SILENT_LIMIT and not state.not_held, "; ".join(parts)


# --- a machine that only sends ---------------------------------------------------------


@dataclass(frozen=True)
class Health:
    """What `ccw doctor` says where nothing but the sends keeps the sessions. Each line is
    whether it is well, and the words."""

    waiting: str
    overdue: tuple[bool, str]
    send: tuple[bool, str]


def health(config: Config) -> Health:
    """From this machine's own files alone: nobody is asked, and no file is read whole."""
    state = read_state(config.root)
    at = send.now()
    noted, found = send.sessions(homes(config)[0], config.root)
    waiting = [one.modified for one in found if not one.held]
    said = f"Uncaptured: {len(waiting)} session(s) not confirmed by the server yet"
    if waiting:
        said += f", the oldest last changed {_hours(at - min(waiting))} ago"
    missed = [
        one.path
        for one in found
        if not one.known and state.yes_from is not None and one.touched < state.yes_from
    ]
    overdue = True, "nothing overdue"
    if not noted:
        overdue = True, (
            "cannot be told: this machine's note of what was sent is missing;"
            " the next send makes a new one"
        )
    elif missed:
        name = "".join(one if one.isprintable() else "?" for one in missed[0])
        overdue = False, (
            f"{_count(len(missed), 'session')} OVERDUE: the last yes did not cover"
            f" {'it' if len(missed) == 1 else 'them'}, e.g. {name};"
            " `ccw send` says what was left out, and why"
        )
    return Health(said, overdue, _verdict(state, at, found))


def _verdict(state: State, at: float, found: Sequence[send.SessionFile]) -> tuple[bool, str]:
    """Well when the server said yes lately. A machine that was off is given its chance
    first, and a machine in use where nothing tries any more is not."""
    if state.not_held:
        return False, (
            f"{_count(state.not_held, 'file')} not held at the last answer;"
            " `ccw send` names them"
        )
    if state.last_yes is None:
        return False, "the server has never said yes here, or that was lost; run `ccw send`"
    if state.last_yes > at + AHEAD_LIMIT:
        return False, (
            "the last yes is dated in the future, so a clock was wrong; run `ccw send`"
        )
    said = f"last yes {_hours(at - state.last_yes)} ago"
    start = state.last_yes
    if state.back_since is not None and start < state.back_since <= at + AHEAD_LIMIT:
        start = state.back_since
        said += f"; this machine was off, and came back {_hours(at - start)} ago"
    if at - start < SILENT_LIMIT:
        return True, said
    last_try = state.last_yes if state.last_try is None else state.last_try
    if last_try - start >= TRIED_LIMIT:
        return False, f"{said}, and no try since had one; run `ccw send` to see why"
    said += f", and nothing was tried for {_hours(at - last_try)}"
    if any(one.modified > last_try + OFF_LIMIT and at - one.modified >= IDLE_LIMIT
           for one in found):
        return False, (
            f"{said} while sessions went on: the job that sends does not run;"
            " run `ccw send`, and look at the job"
        )
    return True, f"{said}: this machine was off, and its next send is due"


# --- the three ways in -----------------------------------------------------------------


def run(config: Config, *, full: bool, wait_minutes: int = WAIT_MINUTES) -> Answer:
    """`ccw send` and `ccw send --all`."""
    if is_off(config):
        return Answer(OFF, ("Sending is off: no [send] table names a server.",))
    if not full and is_quiet(config):
        return Answer(CANNOT_TELL, ("CANNOT TELL. not now: this is the quiet time.",))
    try:
        done = _attempt(
            config, full=full, wait_seconds=wait_minutes * 60.0, lock_wait=LOCK_WAIT
        )
    except send.Busy:
        return Answer(CANNOT_TELL, ("CANNOT TELL. another send is still running.",))
    missing = send.missing(config.root)
    answer = _answer(done, missing)
    _record(config, done, answer.code, len(missing))
    if config.send_only and answer.code == YES:
        try:
            sweep.write_sent_heartbeat(config, send.now())
        except OSError as exc:
            print(f"send: {sweep.HEARTBEAT_LOCAL} not written: {exc}", file=sys.stderr)
    if len(answer.names) > NAMES_SHOWN:
        _keep_names(config, answer.names)
    if missing:
        send.settle(config.root, None, told=missing)
    return answer


def _keep_names(config: Config, names: Sequence[str]) -> None:
    data = "\n".join([*names, ""]).encode("utf-8", "surrogateescape")
    try:
        store.atomic_write(config.root / NAMES_FILE, data)
    except OSError as exc:
        print(f"send: the names could not be saved: {exc}", file=sys.stderr)


def after_session(config: Config) -> None:
    """The send a session's end starts. It leaves a mark, and ends when another run saw
    the mark or will see it. It never waits for a receipt."""
    if is_off(config):
        return
    # A first full send is large, and its hour is chosen. No session's end begins it,
    # except where nothing else would keep the session.
    if not config.send_only and read_state(config.root).last_full_yes is None:
        return
    config.root.mkdir(parents=True, exist_ok=True)
    mark = json.dumps(secrets.token_hex(8)).encode("ascii")
    store.atomic_write(config.root / WANTED_FILE, mark)
    # Looked at again after the lock is let go: an end that found it held left its mark
    # before that, so one of the two always sees it.
    while _unserved(config) and store.acquire_lock(config.root, ENDS_LOCK):
        try:
            if not _serve_ends(config):
                return
        finally:
            store.release_lock(config.root, ENDS_LOCK)


def _unserved(config: Config) -> bool:
    wanted = _bytes_of(config.root / WANTED_FILE)
    return wanted != _bytes_of(config.root / SERVED_FILE)


def _serve_ends(config: Config) -> bool:
    """One send for every session that ended. False when it is not to be tried again
    now: the mark stays, and the next send of any kind brings the files."""
    time.sleep(GATHER_SECONDS)
    if not _unserved(config):
        return True
    if is_quiet(config):
        return False
    try:
        done = _attempt(config, full=False, wait_seconds=None, lock_wait=ENDS_WAIT)
    except send.Busy:
        return False  # that one looks for the mark when it is done
    _record(config, done, CANNOT_TELL, len(send.missing(config.root)))
    return not done.stopped


def dry_run(config: Config, *, full: bool) -> Answer:
    """Counts only: contacts nothing, writes nothing."""
    found, left = homes(config)
    try:
        plan = send.plan(found, config.root, full=full)
    except OSError as exc:
        return Answer(CANNOT_TELL, (f"CANNOT TELL. {exc}",))
    first = f"Would copy {_count(plan.copied, 'file')}, {plan.size:,} bytes."
    second = f"On the list: {_count(plan.listed, 'file')}. A count only: no server was asked."
    return Answer(YES, (first, second, *_left_out([*left, *plan.not_sent])))
