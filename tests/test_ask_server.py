"""Oracle tests: the verbs that ask the server (#11540, stage 3), against a stand-in that
runs the real `ccw answer` with an environment of its own.

Nothing here reaches a real server, a real key, a real archive or a real Claude home."""

import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Generator
from pathlib import Path

import ask_world
import pytest
from ask_world import World

from cc_warehouse import ask, menu
from cc_warehouse.config import load_config
from conftest import CliResult, run_ccw, tree_snapshot

ANSWERED_BADLY = 3
WRONG_USE = 2


@pytest.fixture()
def world(
    ccw_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[World]:
    yield from ask_world.make(ccw_env, tmp_path, monkeypatch)


# --- the same answer -------------------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        ["status"],
        ["search", "zebra"],
        ["search", "zebra", "crossing"],
        ["search", "zebra crossing", "--messages"],
        ["search", "--limit=1", "zebra"],
        ["search", "--limit", "1", "zebra", "--all"],
        ["search", "zebra", "--since", "2026-01-06"],
        ["search", "zebra", "--until", "2026-01-05"],
        ["search", "zebra", "--project", "no-such"],
        ["search", "zebra OR crossing", "--fts"],
        ["search", "nothing-has-this"],
        ["search", 'bad "fts', "--fts"],
        ["search", "$(id) `id` ; & | > 'x' \"y\" * \\ é 日本"],
    ],
)
def test_the_answer_is_the_servers_own(world: World, args: list[str]) -> None:
    own = world.there(*args)
    asked = world.asks(*args)
    assert (asked.code, asked.out, asked.err) == (own.code, own.out, own.err)
    assert len(world.calls()) == 1


def test_health_is_what_doctor_says_on_the_server(world: World) -> None:
    own = world.there("doctor")
    config = load_config(env=world.mac)
    said = ask.ask(config, menu.Question("health", (), {}, ask_world.MAC_ZONE))
    assert (said.code, said.err) == (own.code, own.err)
    unlike = [
        (one.split()[0], two.split()[:2])
        for one, two in zip(own.out.splitlines(), said.out.splitlines(), strict=True)
        if one != two
    ]
    # The newest folders are out of sight there: left out, and never called missing.
    assert unlike and all(after[0] == "ok" for _before, after in unlike)
    assert said.out.count("cannot see the session folders") == 2


def test_days_and_times_are_the_askers(world: World) -> None:
    """The server runs on UTC, where the late session is still on the 5th."""
    found = world.asks("search", "zebra", "--since", "2026-01-06", "--messages")
    assert "a late [zebra]" in found.out
    assert "crossing" not in found.out
    assert "7:00 AM 6 Jan 2026" in found.out


# --- what travels ----------------------------------------------------------------------


def test_only_one_fixed_word_is_on_the_command_line(world: World) -> None:
    world.configure(
        'to = "ask@box.example"\nkey = "/keys/ask"\nport = 2222\nkey_provider = "/usr/lib/p.dylib"'
    )
    world.asks("search", "private words", "--project", "widget")
    ((host, words, options, question),) = world.calls()
    assert (host, words) == ("ask@box.example", ["ask"])
    assert {
        "-F /dev/null",
        "-i /keys/ask",
        "-p 2222",
        "-o IdentitiesOnly=yes",
        "-o IdentityAgent=none",
        "-o BatchMode=yes",
        "-o StrictHostKeyChecking=yes",
        "-o SecurityKeyProvider=/usr/lib/p.dylib",
    } <= set(options)
    assert json.loads(question)["words"] == ["private words"]
    assert world.mac["HOME"] not in question


# --- off, and wrong settings -----------------------------------------------------------


def test_with_no_ask_table_nothing_is_asked_and_nothing_changes(world: World) -> None:
    settings = Path(world.mac["HOME"]) / ".config/cc-warehouse/config.toml"
    settings.write_text("")
    bare = {**world.mac, "PATH": os.environ["PATH"]}
    bare.pop("CCW_STAND_IN")
    for args in (["status"], ["search", "zebra"], []):
        assert world.asks(*args) == run_ccw(args, bare)
    assert "no search index yet" in world.asks("search", "zebra").err
    assert world.calls() == []


def test_a_wrong_ask_table_stops_the_verb_and_never_answers_from_here(
    world: World, tmp_path: Path
) -> None:
    world.configure('to = "ask@box.example"')
    for args in (
        ["status"],
        ["search", "zebra"],
        ["share", "s:0123", "--out", str(tmp_path / "site")],
        ["render", "--session", "s:0123", "--open"],
    ):
        result = world.asks(*args)
        assert (result.code, result.out) == (WRONG_USE, "")
        assert "[ask].key" in result.err
        assert len(result.err.splitlines()) == 1
    assert world.calls() == []


def test_no_config_is_an_answer_from_here(world: World) -> None:
    assert "no search index yet" in world.asks("search", "zebra", "--no-config").err
    assert world.calls() == []


def test_an_update_with_nothing_of_its_own_says_so(world: World) -> None:
    result = world.asks("search", "--update")
    assert (result.code, result.err) == (0, "")
    assert "the server keeps the index" in result.out
    assert world.calls() == []


def test_bare_ccw_asks_nothing_and_says_what_to_type(world: World) -> None:
    result = world.asks()
    assert result.code == 0
    assert "ccw status" in result.out.splitlines()[0]
    assert "usage: ccw" in result.out
    assert world.calls() == []


@pytest.mark.parametrize(
    "args",
    [
        ["zebra", "--project", "--update"],
        ["zebra", "--project"],
        ["zebra", "--limit", "201"],
        ["zebra", "--limit", "none"],
        ["zebra", "--since", "soon"],
        [],
    ],
)
def test_what_would_be_refused_never_leaves(world: World, args: list[str]) -> None:
    if "--update" in args:
        # The flag wins wherever it stands, as it always did; still nothing is asked.
        world.asks("search", *args)
    else:
        result = world.asks("search", *args)
        assert (result.code, result.out) == (WRONG_USE, "")
        assert len(result.err.splitlines()) == 1
    assert world.calls() == []


# --- when it goes wrong ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("fault", "says"),
    [
        ("away", "did not answer"),
        ("shut-out", "did not let this machine in"),
        ("other-host", "is not the server"),
        ("gate", "refused"),
        ("noise", "not a whole answer"),
        ("old", "not a whole answer"),
        ("nothing", "not a whole answer"),
        ("cut", "not a whole answer"),
        ("cut-end", "not a whole answer"),
        ("flood", "too long"),
        ("say [1]\n", "not a whole answer"),
        ('say {"answer": 1}\n', "not a whole answer"),
        ('say {"answer": 2, "ccw": "9"}\n', "version"),
        ("say " + "[" * 50_000 + "\n", "not a whole answer"),
    ],
)
@pytest.mark.parametrize("args", [["status"], ["search", "private-word"]])
def test_a_failure_is_one_plain_line_and_no_part_of_an_answer(
    world: World, fault: str, says: str, args: list[str]
) -> None:
    world.fault(fault)
    result = world.asks(*args)
    assert (result.code, result.out) == (ANSWERED_BADLY, "")
    assert says in result.err
    assert len(result.err.splitlines()) == 1
    assert "box.example" not in result.err
    (row,) = world.mac_log()
    assert row["status"] == "ask-failed"
    assert "private-word" not in json.dumps(row)


@pytest.mark.parametrize(
    "data",
    [
        None,
        {"rows": "x", "total": 1, "labels": []},
        {"rows": [["a", "b", "c", "d"]], "total": 1, "labels": []},
        {"rows": [[1.0, "b", "c"]], "total": 1, "labels": []},
        {"rows": [], "total": "1", "labels": []},
        {"rows": [], "total": 1, "labels": [], "notes": [["a"]]},
    ],
)
def test_results_of_another_form_are_not_an_answer(world: World, data: object) -> None:
    row = {"answer": 1, "ccw": "x", "refused": None, "exit": 0, "out": "", "err": "", "data": data}
    world.fault(f"say {json.dumps(row)}\n")
    result = world.asks("search", "zebra")
    assert (result.code, result.out) == (ANSWERED_BADLY, "")
    assert "not a whole answer" in result.err


def test_search_with_no_network_says_what_to_do_instead(world: World) -> None:
    world.fault("away")
    said = world.asks("search", "zebra").err
    assert "index is on the server" in said
    assert "~/.claude/projects" in said


def test_a_whole_answer_counts_though_the_line_dropped_after_it(world: World) -> None:
    world.fault("drop-after")
    assert world.asks("search", "zebra") == world.there("search", "zebra")


def test_a_server_that_says_nothing_is_not_waited_for_for_ever(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.fault("hang")
    monkeypatch.setattr(ask, "WAIT_SECONDS", 1.0)
    began = time.monotonic()
    with pytest.raises(ask.Failed, match="took too long"):
        ask.ask(load_config(env=world.mac), menu.Question("status", (), {}, "UTC"))
    assert time.monotonic() - began < 30


def test_no_ssh_program_is_said_plainly(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", "/nowhere")
    with pytest.raises(ask.Failed, match="could not be started"):
        ask.ask(load_config(env=world.mac), menu.Question("status", (), {}, "UTC"))


def test_another_version_on_the_server_is_said(world: World) -> None:
    row = {"answer": 1, "ccw": "9.9.9", "refused": None, "exit": 0, "out": "all well\n", "err": ""}
    world.fault(f"say {json.dumps(row)}\n")
    result = world.asks("status")
    assert (result.code, result.out) == (0, "all well\n")
    assert "9.9.9" in result.err
    assert len(result.err.splitlines()) == 1


def _both(result: CliResult) -> tuple[str, str]:
    return result.out, result.err


def test_an_answer_cannot_drive_the_terminal(world: World) -> None:
    bad = "a\x1b]0;title\x07\x1b[2Jb\rc\x9b1m\u202ed\x7f\ud800\ttab é\n"
    row: dict[str, object] = {
        "answer": 1, "ccw": "x\x1b[1m", "refused": None, "exit": 0, "out": bad, "err": bad,
        "data": {"rows": [[-1.0, bad, bad, bad]], "total": 1, "labels": [], "notes": [[bad, bad]]},
    }
    world.fault(f"say {json.dumps(row)}\n")
    for said in (*_both(world.asks("status")), world.asks("search", "x").out):
        assert not set(said) & set("\x1b\x07\r\x9b\u202e\x7f\ud800")
        assert "a\\x1b]0;title\\x07\\x1b[2Jb\\x0dc\\x9b1m\\u202ed\\x7f\\ud800\ttab é\n" in said


# --- the server's side -----------------------------------------------------------------


def _answer(env: dict[str, str], question: bytes) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, "-m", "cc_warehouse", "answer"],
        input=question, capture_output=True, env=env, timeout=60,
    )


QUESTIONS = (
    menu.Question("status", (), {}, "UTC"),
    menu.Question("health", (), {}, "UTC"),
    menu.Question("search", ("zebra",), {"messages": True}, "UTC"),
    menu.Question("find", (), {"since": "2026-01-01"}, "UTC"),
)


def test_answering_writes_nothing_and_logs_nothing(world: World, tmp_path: Path) -> None:
    before = tree_snapshot(tmp_path)
    for one in QUESTIONS:
        done = _answer(world.answering, menu.write(one))
        assert (done.returncode, done.stderr) == (0, b"")
        assert json.loads(done.stdout)["refused"] is None
    bad = _answer(world.answering, b"private-word")
    assert (bad.returncode, bad.stderr) == (menu.REFUSED, b"")
    assert tree_snapshot(tmp_path) == before


def test_answering_takes_no_argument(world: World) -> None:
    for more in (["status"], ["--config", "/etc/passwd"], ["--no-config"]):
        done = run_ccw(["answer", *more], world.answering, stdin="")
        assert (done.code, done.out) == (WRONG_USE, "")


def test_each_question_is_answered_where_nothing_can_be_written(world: World) -> None:
    """The world is shut already: this proves that it is, and that it changes nothing."""
    if os.geteuid() == 0:
        pytest.skip("root may write anywhere, so this would prove nothing")
    for place in (world.server_root, world.seen):
        with pytest.raises(PermissionError):
            (place / "probe").write_bytes(b"")
    shut = [_answer(world.answering, menu.write(one)).stdout for one in QUESTIONS]
    world.open()
    assert [_answer(world.answering, menu.write(one)).stdout for one in QUESTIONS] == shut
    assert all(json.loads(one)["refused"] is None for one in shut)
    assert list(world.answer_home.iterdir()) == []


def test_find_says_where_a_session_lies_and_nothing_it_holds(world: World) -> None:
    done = _answer(world.answering, menu.write(QUESTIONS[3]))
    rows = json.loads(done.stdout)["data"]["rows"]
    assert len(rows) == 2
    for row in rows:
        assert list((world.archive / row[6]).glob(f"{row[5]}.*"))
    assert b"zebra" not in done.stdout


def test_a_server_with_no_index_says_that_it_has_none(world: World) -> None:
    world.open()
    (world.server_root / "search.sqlite").rename(world.top / "gone")
    result = world.asks("search", "zebra")
    assert (result.code, result.out) == (ANSWERED_BADLY, "")
    assert "the server has no search index yet" in result.err
    assert "--update" not in result.err


@pytest.mark.parametrize(
    ("name", "args"), [("catalog.sqlite", ["status"]), ("search.sqlite", ["search", "zebra"])]
)
def test_a_question_that_meets_the_nightly_write_says_busy(
    world: World, name: str, args: list[str]
) -> None:
    world.open()
    with contextlib.closing(sqlite3.connect(world.server_root / name)) as conn:
        conn.execute("BEGIN EXCLUSIVE")
        result = world.asks(*args)
        conn.rollback()
    assert (result.code, result.out) == (ANSWERED_BADLY, "")
    assert "busy with its nightly run; try again" in result.err


def test_neither_database_needs_a_second_file_to_be_read(world: World) -> None:
    """In SQLite's WAL mode a reader with no right to write may fail. Bytes 18 and 19 of
    the file say the mode: 1 is a rollback journal, 2 is WAL."""
    for name in ("catalog.sqlite", "search.sqlite"):
        assert (world.server_root / name).read_bytes()[18:20] == b"\x01\x01", name


def test_the_server_stops_itself_when_a_verb_never_ends(world: World) -> None:
    script = (
        "import time\n"
        "from cc_warehouse import answer\n"
        "def slow(args):\n"
        "    print('half')\n"
        "    time.sleep(60)\n"
        "    return answer.Ran(0)\n"
        "answer.run({'status': slow}, seconds=0.5)\n"
    )
    began = time.monotonic()
    done = subprocess.run(
        [sys.executable, "-c", script],
        input=menu.write(QUESTIONS[0]), capture_output=True, env=world.server, timeout=30,
    )
    assert time.monotonic() - began < 20
    assert done.returncode == menu.LATE
    reply = json.loads(done.stdout)
    assert "too long" in reply["refused"]
    assert reply["out"] == ""
