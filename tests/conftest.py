"""Shared fixtures and black-box helpers for the cc-warehouse oracle suite.

Oracle tests are derived from SPEC (KEEP column), DESIGN (rules R1-R14), and
FINDINGS (F1-F10 verification hooks) per HARNESS section 5. They are written
BEFORE the implementation and are expected to be red for the right reason
(missing implementation) until the corresponding slice lands. Tests invoke ccw
verbs (in-process via cc_warehouse.cli.main, or as subprocesses where process
boundaries matter) and the public module API only; never private helpers, and
nothing is ported from the specimen suite (FINDINGS F6).
"""

import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from collections.abc import Generator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import cast

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src" / "cc_warehouse"
TESTS_ROOT = Path(__file__).resolve().parent

DEFAULT_UUID = "11111111-2222-3333-4444-555555555555"
DEFAULT_CWD = "/home/alice/projects/widget"

# A pid far above any real pid_max, used to fabricate stale locks.
DEAD_PID = 999_999_999

# ---------------------------------------------------------------------------
# Wall-clock budgets on a busy machine (2026-11-02, #4520)
# ---------------------------------------------------------------------------
# The principal's Mac is often busy (load average 10 to 50 on 10 cores has been
# seen), and a test that asserts "this returned in under N seconds" then fails
# for a reason that is not in the code. Two rules:
#
#  1. Every wall-clock limit goes through `wall_budget`, which stretches it by how
#     oversubscribed the CPUs are (1-minute load over core count, at least 1, at
#     most WALL_BUDGET_MAX_STRETCH). On a calm machine the limit is unchanged, so
#     the test still guards the real property (Claude Code kills a hook at ~1.5 s).
#  2. Every such failure message carries `load_note()`, and the run's header and
#     summary print the load at start and end, so a red timing test says by
#     itself whether the machine was busy. A failure at stretch 1.0 is a real one.
#
# CPU only: stdlib has no portable memory-pressure reading, and swap shows up as
# load anyway.
WALL_BUDGET_MAX_STRETCH = 4.0


def load_stretch() -> float:
    try:
        one_minute = os.getloadavg()[0]
    except OSError:
        return 1.0
    return min(max(1.0, one_minute / (os.cpu_count() or 1)), WALL_BUDGET_MAX_STRETCH)


def wall_budget(seconds: float) -> float:
    return seconds * load_stretch()


def load_note() -> str:
    try:
        one, five, _ = os.getloadavg()
    except OSError:
        return "load unknown"
    return (
        f"load {one:.1f}/{five:.1f} on {os.cpu_count()} cores, "
        f"limit stretched x{load_stretch():.2f}"
    )


def pytest_report_header() -> str:
    return f"machine at start: {load_note()}"


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    terminalreporter.write_line(f"machine at end: {load_note()}")


# ---------------------------------------------------------------------------
# Shards (#8378): `pytest tests/ --shard I/N` runs only shard I of N.
# ---------------------------------------------------------------------------
# The whole suite takes about 8 minutes. The 3090 runs separate tr-run calls side
# by side (32 slots) but the suites inside one call one after another, so the
# split is N separate calls, one per shard. Files are dealt out by their measured
# seconds in tests/shard-times.json (largest first, each to the lightest shard);
# a file the table does not know counts UNKNOWN_FILE_SECONDS. Every shard process
# sees the same file list, so all N agree on the deal without talking. Without
# --shard nothing changes: plain `pytest` still runs everything.

SHARD_TIMES = TESTS_ROOT / "shard-times.json"
UNKNOWN_FILE_SECONDS = 1.0
_SHARD_PLAN: pytest.StashKey[tuple[int, dict[str, int]]] = pytest.StashKey()


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--shard",
        default=None,
        metavar="I/N",
        help="run only shard I of N of tests/ (balanced by tests/shard-times.json)",
    )


def parse_shard(value: str) -> tuple[int, int]:
    """'2/4' -> (2, 4); anything else is a usage error."""
    match = re.fullmatch(r"\s*(\d+)\s*/\s*(\d+)\s*", value)
    if match is None:
        raise pytest.UsageError(f"--shard wants I/N, such as 2/4; got {value!r}")
    index, count = int(match.group(1)), int(match.group(2))
    if not 1 <= index <= count:
        raise pytest.UsageError(f"--shard {value}: I must be between 1 and N")
    return index, count


def shard_plan(
    files: Sequence[str],
    seconds: Mapping[str, float],
    together: Sequence[Sequence[str]],
    count: int,
) -> dict[str, int]:
    """Deal every name in `files` to exactly one shard, 1..count.

    Files in one `together` group travel as one unit, and groups go first, so the
    heavy one is always in shard 1: the test runner gives that shard the memory it
    needs. Then units go largest first
    (ties by name) to the shard with the least load so far (ties to the lowest
    number), so the deal depends only on its inputs."""
    present = set(files)
    grouped: set[str] = set()
    units: list[list[str]] = []
    for group in together:
        members = sorted(name for name in group if name in present and name not in grouped)
        if members:
            units.append(members)
            grouped.update(members)
    units.extend([name] for name in sorted(present - grouped))

    def weight(unit: list[str]) -> float:
        return sum(seconds.get(name, UNKNOWN_FILE_SECONDS) for name in unit)

    units.sort(key=lambda unit: (unit[0] not in grouped, -weight(unit), unit[0]))
    loads = [0.0] * count
    plan: dict[str, int] = {}
    for unit in units:
        lightest = min(range(count), key=lambda i: (loads[i], i))
        loads[lightest] += weight(unit)
        for name in unit:
            plan[name] = lightest + 1
    return plan


def load_shard_times() -> tuple[dict[str, float], list[list[str]]]:
    data = cast(dict[str, object], json.loads(SHARD_TIMES.read_text()))
    seconds = cast(dict[str, float], data.get("seconds", {}))
    together = cast(list[list[str]], data.get("together", []))
    return seconds, together


def suite_files() -> list[str]:
    return sorted(path.name for path in TESTS_ROOT.glob("test_*.py"))


def pytest_configure(config: pytest.Config) -> None:
    value = cast(str | None, config.getoption("--shard"))
    if value is None:
        return
    index, count = parse_shard(value)
    seconds, together = load_shard_times()
    config.stash[_SHARD_PLAN] = (index, shard_plan(suite_files(), seconds, together, count))


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    """Skip, before import, every top-level test file another shard owns."""
    if _SHARD_PLAN not in config.stash or collection_path.resolve().parent != TESTS_ROOT:
        return None
    index, plan = config.stash[_SHARD_PLAN]
    owner = plan.get(collection_path.name)
    if owner is None or owner == index:
        return None
    return True

# ---------------------------------------------------------------------------
# Audit-hook file-open counter (FINDINGS F5). Audit hooks cannot be removed,
# so one process-global hook dispatches to whichever recorders are active.
# ---------------------------------------------------------------------------

_OPEN_RECORDERS: list[tuple[str, list[str]]] = []


def _audit(event: str, args: tuple[object, ...]) -> None:
    if event != "open" or not _OPEN_RECORDERS:
        return
    path = str(args[0])
    for prefix, sink in list(_OPEN_RECORDERS):
        if path.startswith(prefix):
            sink.append(path)


sys.addaudithook(_audit)


@contextlib.contextmanager
def record_opens(prefix: Path) -> Generator[list[str]]:
    """Record every file open under `prefix` for the duration of the block."""
    sink: list[str] = []
    rec = (str(prefix), sink)
    _OPEN_RECORDERS.append(rec)
    try:
        yield sink
    finally:
        _OPEN_RECORDERS.remove(rec)


# ---------------------------------------------------------------------------
# CLI invocation helpers
# ---------------------------------------------------------------------------

_CCW_SHIM = "import sys; from cc_warehouse.cli import main; sys.exit(main())"


@dataclass(frozen=True)
class CliResult:
    code: int
    out: str
    err: str


def run_ccw(
    args: Sequence[str],
    env: Mapping[str, str],
    stdin: str | None = None,
    timeout: float = 60,
) -> CliResult:
    """Run one ccw invocation as a real subprocess (process boundary matters)."""
    proc = subprocess.run(
        [sys.executable, "-c", _CCW_SHIM, *args],
        input=stdin,
        capture_output=True,
        text=True,
        env=dict(env),
        timeout=timeout,
    )
    return CliResult(proc.returncode, proc.stdout, proc.stderr)


def spawn_ccw(
    args: Sequence[str],
    env: Mapping[str, str],
    stdin: str,
) -> subprocess.Popen[str]:
    """Start one ccw invocation without waiting (concurrency tests, F3)."""
    proc = subprocess.Popen(
        [sys.executable, "-c", _CCW_SHIM, *args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=dict(env),
    )
    assert proc.stdin is not None
    proc.stdin.write(stdin)
    proc.stdin.close()
    return proc


def run_cli(args: Sequence[str], stdin: str | None = None) -> CliResult:
    """Run one ccw invocation in-process (enables monkeypatching and audit hooks)."""
    from cc_warehouse.cli import main

    out, err = io.StringIO(), io.StringIO()
    old_stdin = sys.stdin
    if stdin is not None:
        sys.stdin = io.StringIO(stdin)
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = main(list(args))
            except SystemExit as exc:  # argparse usage errors and passthroughs
                code = exc.code if isinstance(exc.code, int) else 1
    finally:
        sys.stdin = old_stdin
    return CliResult(code, out.getvalue(), err.getvalue())


# ---------------------------------------------------------------------------
# Sandboxed environment: nothing a test does may touch the real account
# ---------------------------------------------------------------------------


@pytest.fixture()
def ccw_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Sandboxed HOME, USER, and warehouse root, applied to this process and
    returned as the full environment for subprocess invocations.

    `CCW_DESKTOP_ALERTS=0` is set here for every test, real leak found and fixed
    2026-09-09: `notify.alert` fires a REAL macOS notification whenever
    `config.desktop_alerts` is true (the default) and `sys.platform == "darwin"`
    (real, on this machine) - and a `config.toml` a test writes for its OWN
    purposes never mentions this key, so the true default silently applied. Two
    fixture UUIDs/names this suite already used everywhere
    (`d3111111-2222-3333-4444-555555555551`, `zzz-probe`) leaked as two live
    desktop popups mid-session, confirmed by reading the exact code that builds
    both message strings (`capture.announce_sidecar_anomaly`). An env var
    override survives regardless of what any test's own `config.toml` says
    (env beats file, DESIGN section 8's own precedence order), which a
    same-shaped fix scoped to this fixture's own config.toml write could not:
    a per-file/per-test monkeypatch was tried first and rejected, because
    `run_ccw`-based tests spawn a REAL subprocess and an in-process monkeypatch
    cannot reach across that boundary - confirmed live by finding a THIRD,
    unmocked leak inside `test_sidecar_signal.py` itself, a file that already
    mocks `notify.alert` carefully for its OTHER (in-process, `run_cli`) tests.
    A test that wants the REAL alert behavior still can: `test_sidecar_signal.py`'s
    own `alert()` unit tests construct `Config(...)` directly, bypassing
    `load_config()` and this env var entirely, and its dedup tests monkeypatch
    `notify.alert` itself, which never reads this flag either way."""
    home = tmp_path / "home"
    (home / ".claude" / "projects").mkdir(parents=True)
    root = tmp_path / "warehouse"
    env = {
        "HOME": str(home),
        "USER": "alice",
        "PATH": os.environ.get("PATH", ""),
        "CCW_ROOT": str(root),
        "CCW_DESKTOP_ALERTS": "0",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("CCW_SKIP_HOOK", raising=False)
    # An ambient XDG_CONFIG_HOME (real machines rarely set one; GitHub's
    # ubuntu-latest runner does) would otherwise outrank config.py's own
    # $HOME/.config fallback for every in-process run_cli() call, sending it
    # to a real directory instead of this sandbox's. The ~23 test helpers
    # across this suite that write a config.toml under $HOME/.config and set
    # env["XDG_CONFIG_HOME"] to match are all trying to guarantee exactly
    # this - they set it on a subprocess-only dict, never on the real
    # process env, so it silently never took effect for run_cli() at all.
    # Found 2026-09-06: 22 tests failed only on GitHub CI for this reason.
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    return env


def version_name(name: str, data: bytes) -> str:
    """The name a changed side file is kept under (DESIGN 15, 2026-12-25)."""
    path = Path(name)
    return f"{path.stem}.{hashlib.sha256(data).hexdigest()[:12]}{path.suffix}"


def block_version(archived: Path, data: bytes) -> None:
    """Fill the version name `data` would take beside `archived` with other
    bytes: the one way left to make a side file refused, for the tests of how a
    refusal is reported."""
    archived.with_name(version_name(archived.name, data)).write_bytes(b"other bytes hold this name")


def mark_archive(archive_root: Path, zone: str = "UTC") -> Path:
    """Make `archive_root` a proven archive root for `zone` (ticket 44a).

    Every writer now refuses an archive root without `_archive-root.json`, so a
    test that configures `archive_root` and then captures, sweeps, builds or
    imports marks it first, exactly as an operator runs `ccw archive --to DIR
    --init` once. The marker comes from the product's own `init_root`, never
    typed by hand, so the fixture cannot drift from what the real tool writes.
    Creates the directory, parents included: a test's tmp_path is not a mount
    point, and whether a missing parent is refused is `--init`'s own test."""
    from cc_warehouse import archive

    archive_root.mkdir(parents=True, exist_ok=True)
    archive.init_root(archive_root, zone)
    return archive_root


def warehouse_root(env: Mapping[str, str]) -> Path:
    return Path(env["CCW_ROOT"])


def claude_projects(env: Mapping[str, str]) -> Path:
    return Path(env["HOME"]) / ".claude" / "projects"


# ---------------------------------------------------------------------------
# Session payload builders (Claude Code JSONL shapes)
# ---------------------------------------------------------------------------


def entry(
    kind: str,
    content: object,
    ts: str,
    *,
    session_id: str = DEFAULT_UUID,
    cwd: str | None = DEFAULT_CWD,
    **extra: object,
) -> dict[str, object]:
    e: dict[str, object] = {
        "type": kind,
        "timestamp": ts,
        "sessionId": session_id,
        "message": {"role": kind, "content": content},
    }
    if cwd is not None:
        e["cwd"] = cwd
    e.update(extra)
    return e


def jsonl(*entries: Mapping[str, object] | str) -> bytes:
    """Serialize entries to JSONL; a plain string is emitted verbatim (malformed lines)."""
    out = b""
    for e in entries:
        if isinstance(e, str):
            out += e.encode() + b"\n"
        else:
            out += json.dumps(e).encode() + b"\n"
    return out


def basic_session(
    cwd: str = DEFAULT_CWD,
    session_id: str = DEFAULT_UUID,
    prompt: str = "Please fix the flux capacitor",
) -> bytes:
    return jsonl(
        entry(
            "user",
            prompt,
            "2026-01-05T10:00:00.000Z",
            session_id=session_id,
            cwd=cwd,
            gitBranch="main",
            slug="fix-flux",
            version="2.0.0",
        ),
        entry(
            "assistant",
            [{"type": "text", "text": "Done. The capacitor now fluxes."}],
            "2026-01-05T10:00:05.000Z",
            session_id=session_id,
            cwd=cwd,
        ),
    )


def rich_session(cwd: str = DEFAULT_CWD, session_id: str = DEFAULT_UUID) -> bytes:
    """A session exercising the full render surface: thinking, tools, commits,
    system reminders, task notifications, compact continuation, stop-hook prompt."""
    reminder = "<system-reminder>secret internal reminder text</system-reminder>"
    return jsonl(
        entry(
            "user",
            f"First real prompt about widgets\n{reminder}",
            "2026-01-05T10:00:00.000Z",
            session_id=session_id,
            cwd=cwd,
            gitBranch="main",
            slug="widget-work",
            version="2.0.0",
        ),
        entry(
            "assistant",
            [
                {"type": "thinking", "thinking": "deep thoughts about widgets"},
                {"type": "text", "text": "Working on it."},
                {
                    "type": "tool_use",
                    "id": "tu1",
                    "name": "Bash",
                    "input": {"command": "git commit -m widget", "description": "Commit"},
                },
            ],
            "2026-01-05T10:00:05.000Z",
            session_id=session_id,
            cwd=cwd,
        ),
        entry(
            "user",
            [
                {
                    "type": "tool_result",
                    "tool_use_id": "tu1",
                    "content": "[main abc1234] add widget frobnicator\n 1 file changed",
                }
            ],
            "2026-01-05T10:00:06.000Z",
            session_id=session_id,
            cwd=cwd,
        ),
        entry(
            "assistant",
            [
                {
                    "type": "tool_use",
                    "id": "tu2",
                    "name": "Edit",
                    "input": {
                        "file_path": "/home/alice/projects/widget/w.py",
                        "old_string": "old_widget()",
                        "new_string": "new_widget()",
                    },
                },
            ],
            "2026-01-05T10:00:06.000Z",
            session_id=session_id,
            cwd=cwd,
        ),
        entry(
            "user",
            [
                {
                    "type": "tool_result",
                    "tool_use_id": "tu2",
                    "content": (
                        "remote: Create a pull request for 'main' on GitHub by visiting:\n"
                        "remote:   https://github.com/alice/widget/pull/new/main"
                    ),
                }
            ],
            "2026-01-05T10:00:07.000Z",
            session_id=session_id,
            cwd=cwd,
        ),
        entry(
            "user",
            "<task-notification>background task finished</task-notification>",
            "2026-01-05T10:00:08.000Z",
            session_id=session_id,
            cwd=cwd,
        ),
        entry(
            "user",
            "Stop hook feedback: some hook output",
            "2026-01-05T10:00:09.000Z",
            session_id=session_id,
            cwd=cwd,
        ),
        entry(
            "user",
            "Continued conversation summary here",
            "2026-01-05T10:00:10.000Z",
            session_id=session_id,
            cwd=cwd,
            isCompactSummary=True,
        ),
        entry(
            "user",
            "Second real prompt: now document it\nwith a list:\n- alpha\n- beta",
            "2026-01-05T10:01:00.000Z",
            session_id=session_id,
            cwd=cwd,
        ),
        entry(
            "assistant",
            [{"type": "text", "text": "Documented. Trailing fence follows:\n```"}],
            "2026-01-05T10:01:05.000Z",
            session_id=session_id,
            cwd=cwd,
        ),
    )


def matrix_session(cwd: str = DEFAULT_CWD, session_id: str = DEFAULT_UUID) -> bytes:
    """A session carrying one block of EVERY per-variant content class (slice 14).

    rich_session covers thinking, tools, commits and reminders but emits no
    sub-agent, attachment, command or extra block, so it cannot exercise the
    variant x toggle matrix. Each class here carries a unique marker string, so a
    test asserts on presence rather than on layout, and the four rendered files
    are the byte-identical regression anchor for the whole v1.1 flag-group run
    (DESIGN section 15, 2026-08-01, shared rule b).
    """

    def raw(kind: str, ts: str, **extra: object) -> dict[str, object]:
        record: dict[str, object] = {
            "type": kind,
            "timestamp": ts,
            "sessionId": session_id,
            "cwd": cwd,
        }
        record.update(extra)
        return record

    return jsonl(
        entry(
            "user",
            "Prompt about widgets",
            "2026-01-05T10:00:00.000Z",
            session_id=session_id,
            cwd=cwd,
            gitBranch="main",
            slug="widget-work",
            version="2.0.0",
        ),
        entry(
            "assistant",
            [
                {"type": "thinking", "thinking": "deep thoughts about widgets"},
                {"type": "text", "text": "Working on it."},
                {
                    "type": "tool_use",
                    "id": "tu1",
                    "name": "Bash",
                    "input": {"command": "ls widgets", "description": "List widgets"},
                },
            ],
            "2026-01-05T10:00:05.000Z",
            session_id=session_id,
            cwd=cwd,
        ),
        entry(
            "user",
            [
                {
                    "type": "tool_result",
                    "tool_use_id": "tu1",
                    "content": "TOOLRAWMARKER alpha beta",
                }
            ],
            "2026-01-05T10:00:06.000Z",
            session_id=session_id,
            cwd=cwd,
            # The structured payload matters: the unsuffixed `tool_output` key
            # chooses between THIS rendering and the raw text fence above, so a
            # fixture without it cannot observe that key at all.
            toolUseResult={"stdout": "TOOLSTDOUTMARKER alpha", "stderr": "TOOLSTDERRMARKER"},
        ),
        raw(
            "user",
            "2026-01-05T10:00:07.000Z",
            isSidechain=True,
            agentId="scout",
            message={"role": "user", "content": "SUBAGENTMARKER investigate the widget"},
        ),
        raw(
            "assistant",
            "2026-01-05T10:00:08.000Z",
            isSidechain=True,
            agentId="scout",
            message={
                "role": "assistant",
                "content": [{"type": "text", "text": "SUBAGENTREPLY found it"}],
            },
        ),
        raw(
            "attachment",
            "2026-01-05T10:00:09.000Z",
            attachment={
                "type": "file",
                "filename": "ATTACHMARKER.txt",
                "content": {"file": {"content": "attachment body line"}},
            },
        ),
        raw(
            "system",
            "2026-01-05T10:00:10.000Z",
            subtype="local_command",
            content="/COMMANDMARKER --flag",
        ),
        raw("agent-name", "2026-01-05T10:00:11.000Z", agentName="EXTRAMARKER"),
        entry(
            "assistant",
            [{"type": "text", "text": "All done."}],
            "2026-01-05T10:00:12.000Z",
            session_id=session_id,
            cwd=cwd,
        ),
    )


def subagent_session(
    agent_id: str = "a94d30c1d877f964d",
    parent_uuid: str = DEFAULT_UUID,
    cwd: str = DEFAULT_CWD,
    prompt: str = "You are a REUSE-focused reviewer. Review ONLY the diff below.",
) -> bytes:
    """A sub-agent transcript, in the shape real ones have (measured 2026-08-03).

    THE FIELD THAT MATTERS: `sessionId` is the PARENT'S uuid, not the agent's.
    All 1,420 real sub-agent files carry one, so the ruling-(a) test "a file is a
    session if any entry carries a sessionId" says YES to every one of them. That
    is why identity has to key on `agentId`, and why feeding one of these to the
    session writer would land it in the parent's folder under the parent's name.

    `parentUuid`, `agentId`, `timestamp`, `cwd`, `gitBranch` and `version` are
    all present on every entry in the real files.
    """

    def line(role: str, content: object, ts: str) -> dict[str, object]:
        return {
            "type": role,
            "timestamp": ts,
            "sessionId": parent_uuid,  # the PARENT's, deliberately
            "parentUuid": parent_uuid,
            "agentId": agent_id,
            "cwd": cwd,
            "gitBranch": "main",
            "version": "2.1.220",
            "message": {"role": role, "content": content},
        }

    return jsonl(
        line("user", prompt, "2026-05-07T04:00:00.000Z"),
        line(
            "assistant",
            [
                {"type": "text", "text": "I'll analyze this diff for reuse opportunities."},
                {"type": "tool_use", "id": "t1", "name": "Grep", "input": {"pattern": "escape"}},
            ],
            "2026-05-07T04:00:05.000Z",
        ),
        line(
            "user",
            [{"type": "tool_result", "tool_use_id": "t1", "content": "AGENTTOOLRESULT"}],
            "2026-05-07T04:00:06.000Z",
        ),
        line(
            "assistant",
            [{"type": "text", "text": "AGENTFINDING three helpers already exist."}],
            "2026-05-07T04:00:10.000Z",
        ),
    )


def subagent_meta(
    agent_type: str = "Explore", description: str = "Inspect verify hook + reparse path"
) -> bytes:
    """The `.meta.json` Claude Code writes beside each sub-agent transcript. It is
    the ONLY record of what the agent was, so it travels with the payload."""
    return json.dumps(
        {"agentType": agent_type, "description": description, "toolUseId": "toolu_01Ngfw"},
        indent=2,
    ).encode("utf-8") + b"\n"


def write_transcript(
    env: Mapping[str, str],
    data: bytes,
    *,
    session_id: str = DEFAULT_UUID,
    encoded_dir: str = "-home-alice-projects-widget",
    name: str | None = None,
) -> Path:
    """Place a transcript where Claude Code would: ~/.claude/projects/<encoded>/<uuid>.jsonl."""
    project_dir = claude_projects(env) / encoded_dir
    project_dir.mkdir(parents=True, exist_ok=True)
    path = project_dir / (name if name is not None else f"{session_id}.jsonl")
    path.write_bytes(data)
    return path


def hook_payload(
    transcript: Path,
    cwd: str | None = DEFAULT_CWD,
    session_id: str = DEFAULT_UUID,
) -> str:
    payload: dict[str, object] = {
        "session_id": session_id,
        "transcript_path": str(transcript),
    }
    if cwd is not None:
        payload["cwd"] = cwd
    return json.dumps(payload)


# ---------------------------------------------------------------------------
# Catalog access (reading the SQLite file directly is the black-box read path)
# ---------------------------------------------------------------------------


def catalog_path(env: Mapping[str, str]) -> Path:
    return warehouse_root(env) / "catalog.sqlite"


def catalog_rows(env: Mapping[str, str], sql: str, params: Sequence[object] = ()) -> list[object]:
    db = catalog_path(env)
    assert db.exists(), f"catalog missing at {db}"
    with sqlite3.connect(db) as conn:
        return list(conn.execute(sql, tuple(params)).fetchall())


def session_count(env: Mapping[str, str]) -> int:
    if not catalog_path(env).exists():
        return 0
    rows = catalog_rows(env, "SELECT COUNT(*) FROM session")
    first = cast(tuple[int], rows[0])
    return first[0]


# ---------------------------------------------------------------------------
# Filesystem snapshots (read-only-source proofs, F9)
# ---------------------------------------------------------------------------


def settle_render(root: Path, expected: int, timeout: float = 30.0) -> None:
    """Wait until `expected` capture hooks' DETACHED RENDER CHILDREN have finished.

    THE RACE THIS CLOSES, measured 2026-09-08 rather than reasoned about. The hook
    renders in a detached child (SPEC 2.5/5), so `ccw hook` returns BEFORE any
    projection exists. Probed directly: 0 files under `projections/` the instant
    the hook returned, 7 files five seconds later. Any test that snapshots the
    warehouse right after a capture is therefore comparing against a tree that is
    still being written, and the second snapshot legitimately has MORE in it.

    It is not a new race and it is not about anything ticket 38 changed: the same
    probe showed `ccw archive --to` leaving the source warehouse byte-identical.
    It was simply always won locally and always lost on a slower CI runner once
    capture got a little slower. A sleep would trade one flake for another, so
    this polls for the actual finished state and fails loudly on a timeout rather
    than letting a genuinely stuck child pass as "settled".

    TWO CONDITIONS, because neither alone is enough. `expected` is a FLOOR, not a
    count: two payloads carrying the same `sessionId` render into ONE folder, so a
    caller cannot always know the exact number, but it always knows at least one
    must appear. That floor rules out "settled" firing before any child has
    started. The quiet period then rules out stopping between two children.
    """
    deadline = time.monotonic() + timeout
    projections = root / "projections"
    quiet_for = 0.5
    stable_since: float | None = None
    seen: set[str] = set()
    while time.monotonic() < deadline:
        folders = {
            str(d)
            for d in projections.glob("*/*")
            if d.is_dir() and (d / "manifest.json").is_file()
        }
        if folders != seen:
            seen = folders
            stable_since = None
        elif stable_since is None:
            stable_since = time.monotonic()
        if (
            len(seen) >= expected
            and stable_since is not None
            and time.monotonic() - stable_since >= quiet_for
        ):
            return
        time.sleep(0.05)
    raise AssertionError(
        f"render children did not settle within {timeout}s under {projections}"
        f" (saw {len(seen)} folder(s), wanted at least {expected})"
    )


def settle_companions(env: Mapping[str, str], expected: int = 1, timeout: float = 30.0) -> None:
    """Wait until `expected` capture hooks' DETACHED COMPANIONS CHILDREN have finished.

    Ticket 37 Part B moved companion-copying (sub-agents, tool-results/workflows
    sidecars, file-history/todos, the unknown-sibling notice) out of the hook and
    into a detached child, the same shape `settle_render` above already waits
    for. `ccw hook` returns before that child has written anything, so a test
    that fires the hook and immediately reads archived companion content is
    racing a process that has not started yet.

    No quiet period is needed here, unlike `settle_render`: each companions
    child writes exactly one `companions-done` line to `logs/capture.jsonl`
    when it finishes (`cli._log_companions`), and that line is a genuine
    terminal signal rather than a filesystem snapshot that can catch a child
    mid-write. `expected` is a floor on how many hook fires should have spawned
    a fresh companions child - a fire on unchanged transcript bytes is skipped
    before it ever reaches `archive_companions`, so it spawns none and does not
    count.
    """
    settle_log_status(env, "companions-done", expected, timeout)


def log_status_count(env: Mapping[str, str], status: str) -> int:
    """How many `logs/capture.jsonl` lines carry this `status` right now (0 when
    the log does not exist yet). A caller that fires one more detached child
    reads this first, then waits for `settle_log_status(..., count + 1)`, so it
    waits for THAT child rather than one that already finished (#9299)."""
    log = warehouse_root(env) / "logs" / "capture.jsonl"
    if not log.is_file():
        return 0
    done = 0
    for line in log.read_text(encoding="utf-8").splitlines():
        try:
            record = cast(object, json.loads(line))
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            typed = cast(dict[str, object], record)
            if typed.get("status") == status:
                done += 1
    return done


def settle_log_status(
    env: Mapping[str, str], status: str, expected: int = 1, timeout: float = 30.0
) -> None:
    """Wait until `logs/capture.jsonl` holds at least `expected` lines with this
    `status`. The one waiting loop behind `settle_companions`, and the way to wait
    for the detached render child's own terminal line, `render-done`
    (W-20260929-A62), which lands after `companions-done` since "copy, then
    render"."""
    log = warehouse_root(env) / "logs" / "capture.jsonl"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if log_status_count(env, status) >= expected:
            return
        time.sleep(0.05)
    raise AssertionError(
        f"detached children did not settle within {timeout}s under {log}"
        f" (wanted at least {expected} {status!r} line(s))"
    )


# The one line a scheduled job prints as it ends, kept under --quiet
# (W-20261010-A12): "3:51 AM Sat 10 Oct: sweep: 1 items, ..., took 0.4 s".
DATED_RUN_LINE = re.compile(
    r"^\d{1,2}:\d{2} [AP]M [A-Z][a-z]{2} \d{1,2} [A-Z][a-z]{2}: (?P<rest>.+), "
    r"took (?:\d+\.\d s|\d+ s|\d+ min \d+ s|\d+ h \d+ min)$"
)


def the_dated_run_line(out: str, verb: str) -> str:
    """Stdout is exactly one dated run line for `verb`; returns it without
    its time and duration. What `--quiet` leaves since W-20261010-A12."""
    lines = out.splitlines()
    assert len(lines) == 1, f"expected exactly one dated line, got {lines!r}"
    match = DATED_RUN_LINE.match(lines[0])
    assert match is not None, lines[0]
    rest = match.group("rest")
    assert rest.startswith(f"{verb}: "), lines[0]
    return rest


def tree_snapshot(root: Path) -> dict[str, bytes]:
    """Every file under root with its exact bytes; directory set included as keys."""
    snap: dict[str, bytes] = {}
    for path in sorted(root.rglob("*")):
        rel = str(path.relative_to(root))
        if path.is_dir():
            snap[rel + "/"] = b""
        elif path.is_file():
            snap[rel] = path.read_bytes()
    return snap


# ---------------------------------------------------------------------------
# Plugin hook scripts (plugins/cc-capture/hooks/*.py are standalone scripts,
# not a package, so tests import them by path)
# ---------------------------------------------------------------------------

HOOKS_DIR = REPO_ROOT / "plugins" / "cc-capture" / "hooks"


class UrlopenStub:
    """Stands in for the object `urllib.request.urlopen` returns. Both hooks
    report trouble with `urlopen(request, timeout=3).close()` and nothing
    else, so `.close()` is the whole contract. Shared rather than copied:
    the two hook test files each grew their own identical copy, and if a hook
    ever starts reading the response body they must not drift apart."""

    def close(self) -> None:
        return None


def load_hook_module(name: str, filename: str) -> ModuleType:
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, HOOKS_DIR / filename)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# Batch locks held by ANOTHER process (W-20260929-A84). Since locks became
# kernel flocks, writing a live PID into locks/<name> no longer means "held":
# only a process actually holding the flock does. Tests that need a held lock
# use this one helper, so every such test holds it the real way.
# ---------------------------------------------------------------------------

_HOLDER_SCRIPT = """
import sys, time
from pathlib import Path
from cc_warehouse import store
ok = store.acquire_lock(Path(sys.argv[1]), sys.argv[2])
print("held" if ok else "refused", flush=True)
sys.stdin.read()
"""


@contextlib.contextmanager
def lock_held_elsewhere(root: Path, name: str) -> Generator[subprocess.Popen[str]]:
    """Hold locks/<name> under `root` in a separate Python process for the
    duration of the block. The process holds it until its stdin closes (a
    clean exit on leaving the block), or until a test kills it."""
    proc = subprocess.Popen(
        [sys.executable, "-c", _HOLDER_SCRIPT, str(root), name],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline().strip()
        assert line == "held", f"holder process could not take {name}: {line!r}"
        yield proc
    finally:
        if proc.poll() is None:
            assert proc.stdin is not None
            proc.stdin.close()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)


def old_python3() -> tuple[str, tuple[int, int]] | None:
    """A python3 older than the cc-capture hooks' floor (3.10), or None.

    The hooks run under a bare `python3`, which on a stock Mac is Apple's 3.9.
    Looked for in this order: the system paths (a Mac's /usr/bin/python3), a
    `python3.9` on PATH (the 3090 gold image's /usr/local/bin/python3.9), then
    whatever 3.9 uv already knows (`uv python find`, never a download), so the
    old-interpreter tests run off the Mac too wherever a 3.9 exists."""
    candidates = ["/usr/bin/python3", "/usr/local/bin/python3"]
    on_path = shutil.which("python3.9")
    if on_path:
        candidates.append(on_path)
    if shutil.which("uv"):
        found = subprocess.run(
            ["uv", "python", "find", "--no-python-downloads", "3.9"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if found.returncode == 0 and found.stdout.strip():
            candidates.append(found.stdout.strip())
    for path in candidates:
        if not Path(path).is_file():
            continue
        probe = subprocess.run(
            [path, "-c", "import sys; print(sys.version_info[0], sys.version_info[1])"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if probe.returncode != 0:
            continue
        try:
            major, minor = (int(n) for n in probe.stdout.split())
        except ValueError:
            continue
        if (major, minor) < (3, 10):
            return path, (major, minor)
    return None
