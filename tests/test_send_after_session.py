"""Oracle tests: a session's end starts a send, and the capture hook does not change
(#11540, stage 2)."""

import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

import pytest
import remote_world
from remote_world import Remote
from test_send_batch import SESSION, line, listed

from cc_warehouse import send, sending, store
from conftest import (
    basic_session,
    hook_payload,
    lock_held_elsewhere,
    mark_archive,
    run_cli,
    write_transcript,
)


@pytest.fixture()
def remote(
    ccw_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Remote:
    monkeypatch.setattr(sending, "GATHER_SECONDS", 0.0)
    return remote_world.make(ccw_env, tmp_path, monkeypatch)


class Children:
    """Every child process the code tries to start, none of them started."""

    def __init__(self, patch: pytest.MonkeyPatch, broken: str = "") -> None:
        self.started: list[list[str]] = []

        def popen(args: Sequence[str], **_more: object) -> object:
            words = [str(one) for one in args]
            if broken and broken in words:
                raise OSError("no more processes")
            self.started.append(words)
            return object()

        patch.setattr(subprocess, "Popen", popen)

    def verbs(self) -> list[str]:
        return [one[3] for one in self.started if one[1:3] == ["-m", "cc_warehouse"]]


def end_a_session(env: dict[str, str]) -> str:
    path = write_transcript(env, basic_session())
    return run_cli(["hook"], stdin=hook_payload(path)).out


def companions(children: Children) -> None:
    """Run the companions child the hook asked for."""
    (words,) = [one for one in children.started if "companions" in one]
    run_cli(words[3:])


# --- the hook --------------------------------------------------------------------------


@pytest.mark.parametrize("state", ["off", "on", "broken"])
def test_the_hook_does_the_same_whatever_sending_does(
    remote: Remote, ccw_env: dict[str, str], monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    remote.send("--all")
    before = len(remote.calls())
    if state == "off":
        remote.config.write_text("")
    if state == "broken":
        remote.config.write_text("[send]\nto = 5\n")
    children = Children(monkeypatch)
    assert end_a_session(ccw_env) == "ok: captured\n"
    assert sorted(children.verbs()) == ["companions", "render"]
    assert len(remote.calls()) == before


@pytest.mark.parametrize("archive", [False, True])
def test_the_companions_child_starts_the_send_last(
    remote: Remote,
    ccw_env: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    archive: bool,
) -> None:
    if archive:
        remote.configure(top=f'archive_root = "{mark_archive(tmp_path / "archive")}"')
    children = Children(monkeypatch)
    end_a_session(ccw_env)
    companions(children)
    assert children.started[-1][3:] == ["send", "--after-session"]
    assert children.verbs().count("send") == 1


def test_with_sending_off_the_companions_child_starts_none(
    remote: Remote, ccw_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    remote.config.write_text("")
    children = Children(monkeypatch)
    end_a_session(ccw_env)
    companions(children)
    assert "send" not in children.verbs()


def test_a_send_that_cannot_start_harms_nothing(
    remote: Remote, ccw_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote.configure(top=f'archive_root = "{mark_archive(tmp_path / "archive")}"')
    children = Children(monkeypatch, broken="send")
    end_a_session(ccw_env)
    companions(children)
    assert "render" in children.verbs()


def test_a_sweep_starts_no_send(remote: Remote, ccw_env: dict[str, str]) -> None:
    write_transcript(ccw_env, basic_session())
    assert run_cli(["sweep", "--quiet"]).code == 0
    assert remote.calls() == []


# --- the send a session's end starts ---------------------------------------------------


def test_it_sends_nothing_before_a_full_send_had_a_yes(remote: Remote) -> None:
    assert remote.send("--after-session").code == 0
    assert remote.calls() == []
    assert remote.send().code == 0  # a daily yes is not a full one
    before = len(remote.calls())
    remote.send("--after-session")
    assert len(remote.calls()) == before


def ready(remote: Remote) -> int:
    """One full send with a yes, and a session that went on since."""
    assert remote.send("--all").code == 0
    remote.write(SESSION, line("hello") + line("more"))
    return len(remote.lists())


def test_it_sends_and_does_not_wait(remote: Remote) -> None:
    done = ready(remote)
    remote.pauses = 0
    assert remote.send("--after-session").code == 0
    assert [listed(one) for one in remote.lists()[done:]] == [[f".claude/{SESSION}"]]
    assert remote.pauses == 0


def test_in_the_quiet_time_it_sends_nothing(
    remote: Remote, monkeypatch: pytest.MonkeyPatch
) -> None:
    done = ready(remote)

    def quiet(_config: object) -> bool:
        return True

    monkeypatch.setattr(sending, "is_quiet", quiet)
    remote.send("--after-session")
    assert len(remote.lists()) == done


def test_while_another_send_runs_it_leaves_its_mark_and_ends(
    remote: Remote, monkeypatch: pytest.MonkeyPatch
) -> None:
    done = ready(remote)
    monkeypatch.setattr(sending, "ENDS_WAIT", 0.0)
    with lock_held_elsewhere(remote.root, send.LOCK):
        assert remote.send("--after-session").code == 0
        assert len(remote.lists()) == done
    wanted = (remote.root / sending.WANTED_FILE).read_bytes()
    assert wanted != (remote.root / sending.SERVED_FILE).read_bytes()
    # Nobody saw the mark: the next send of any kind brings the file.
    assert remote.send().code == 0
    assert len(remote.lists()) == done + 1


def test_an_end_in_the_middle_of_a_send_gets_one_more(remote: Remote) -> None:
    done = ready(remote)
    mark = remote.root / sending.WANTED_FILE
    grow = f"cat '{remote.home}'/todos/*.json >> '{remote.home / SESSION}'"
    want = f"echo another > '{mark}'"
    remote.faults(f"4 run {grow}; {want}")  # as the first list is on its way
    remote.send("--after-session")
    lists = remote.lists()[done:]
    assert [listed(one) for one in lists] == [[f".claude/{SESSION}"]] * 2


def test_a_server_that_is_away_does_not_make_it_go_round_and_round(remote: Remote) -> None:
    ready(remote)
    before = len(remote.calls())
    remote.faults("* away")
    remote.send("--after-session")
    assert len(remote.calls()) == before + 1


def test_many_ends_at_once_make_one_send(remote: Remote, ccw_env: dict[str, str]) -> None:
    done = ready(remote)
    env = {**ccw_env, "PATH": os.environ["PATH"], "PYTHONPATH": os.environ["PYTHONPATH"],
           "CCW_STAND_IN": str(remote.world)}
    code = (
        "import sys; from cc_warehouse import sending, cli; "
        "sending.GATHER_SECONDS = 4.0; sys.exit(cli.main(['send', '--after-session']))"
    )
    running = [subprocess.Popen([sys.executable, "-c", code], env=env) for _ in range(8)]
    assert [one.wait(timeout=120) for one in running] == [0] * 8
    assert len(remote.lists()) == done + 1


def test_an_end_waits_for_a_run_that_only_takes_in_its_receipt(
    remote: Remote, monkeypatch: pytest.MonkeyPatch
) -> None:
    done = ready(remote)
    real = store.acquire_lock
    tries: list[str] = []

    def busy_at_first(root: Path, name: str) -> bool:
        if name == send.LOCK:
            tries.append(name)
            if len(tries) <= 2:
                return False
        return real(root, name)

    monkeypatch.setattr(store, "acquire_lock", busy_at_first)
    remote.send("--after-session")
    assert len(remote.lists()) == done + 1


def test_no_call_runs_in_the_sessions_own_folder(
    remote: Remote, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It may have been a worktree that is gone by now, and rsync would not start."""
    ready(remote)
    places: list[object] = []
    real = subprocess.run

    def run(*args: Any, **more: Any) -> object:
        places.append(more.get("cwd"))
        return cast(object, real(*args, **more))

    monkeypatch.setattr(subprocess, "run", run)
    remote.send("--after-session")
    assert len(places) == 4
    assert set(places) == {"/"}
