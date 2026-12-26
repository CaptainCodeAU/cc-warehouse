"""Oracle tests: `ccw send`, over the network, against a stand-in server that keeps to
the rules of the real gate (#11540, stage 2; `drop_stand_in.py`).

Nothing here reaches a real server, a real key or a real Claude home."""

import json
import os
import subprocess
import sys
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

import pytest
import remote_world
from remote_world import Remote, when_asked
from test_send_batch import GOOD, PROJECT, SESSION, Row, line, listed, source_state

from cc_warehouse import intake, send, sending, transport
from conftest import tree_snapshot

YES, NO, OFF, CANNOT_TELL = 0, 1, 2, 3


@pytest.fixture()
def remote(
    ccw_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Remote:
    return remote_world.make(ccw_env, tmp_path, monkeypatch)


# --- a good day ------------------------------------------------------------------------


def test_a_send_arrives_whole_and_says_yes(remote: Remote) -> None:
    before = source_state(remote.home)
    result = remote.send()
    assert (result.code, result.err) == (YES, "")
    assert result.out.startswith("YES. ")
    assert f"{len(GOOD)} files" in result.out
    assert remote.kept() == GOOD
    assert source_state(remote.home) == before


def test_the_receipt_is_asked_first_and_the_list_goes_last(remote: Remote) -> None:
    remote.send()
    asked = remote.asked()
    assert asked[0] == "receipt"
    copies = [one for one in asked if one != "receipt"]
    assert copies[-1].endswith("/list.json")
    assert sum(one.endswith("/list.json") for one in copies) == 1


def test_every_call_names_its_key_and_reads_no_ssh_config(remote: Remote) -> None:
    remote.configure('port = 2222\nkey_provider = "/usr/lib/p.dylib"')
    remote.send()
    assert len(remote.calls()) >= 4
    for host, _asked, *options in remote.calls():
        assert host == "drop@box.example"
        assert {
            "-F /dev/null",
            "-i /keys/one",
            "-p 2222",
            "-o IdentitiesOnly=yes",
            "-o IdentityAgent=none",
            "-o BatchMode=yes",
            "-o StrictHostKeyChecking=yes",
            "-o SecurityKeyProvider=/usr/lib/p.dylib",
        } <= set(options)
        assert any(one.startswith("-o ConnectTimeout=") for one in options)
        assert any(one.startswith("-o ServerAliveInterval=") for one in options)


def test_only_what_the_gate_allows_is_asked(remote: Remote) -> None:
    remote.send()
    for asked in remote.asked():
        for word in ("--delete", "--inplace", "--partial", "--append", "--link-dest",
                     "--backup", "--files-from", "--relative", "--sender"):
            assert word not in asked


def test_a_second_send_brings_only_what_is_new(remote: Remote) -> None:
    remote.send()
    remote.write(SESSION, line("hello") + line("more"))
    assert remote.send().code == YES
    assert listed(remote.lists()[-1]) == [f".claude/{SESSION}"]
    assert remote.kept()[SESSION] == line("hello") + line("more")


def test_nothing_new_still_sends_an_empty_list(remote: Remote) -> None:
    remote.send()
    assert remote.send().code == YES
    assert [len(listed(one)) for one in remote.lists()] == [len(GOOD), 0]


def test_a_full_send_lists_everything(remote: Remote) -> None:
    remote.send()
    result = remote.send("--all")
    assert result.code == YES
    assert result.out.startswith("YES. The server holds everything from this machine.")
    assert (remote.lists()[-1]["full"], len(listed(remote.lists()[-1]))) == (True, len(GOOD))


def test_batches_go_one_after_another_and_say_which_they_are(
    remote: Remote, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(send, "MAX_BATCH_FILES", 4)
    assert remote.send().code == YES
    lists = remote.lists()
    assert [(one["number"], one["of"]) for one in lists] == [(1, 3), (2, 3), (3, 3)]
    assert len({str(one["began"]) for one in lists}) == 1
    assert all(str(one["began"]) <= str(one["made"]) for one in lists)
    # One batch is over before the next begins.
    order = [next(p for p in one.split("/") if p.startswith("batch-"))
             for one in remote.asked() if one != "receipt"]
    assert order == sorted(order)
    assert remote.kept() == GOOD


def test_every_home_goes_under_its_own_name(remote: Remote, tmp_path: Path) -> None:
    second = tmp_path / "home/.claude_v2"
    (second / PROJECT).mkdir(parents=True)
    (second / SESSION).write_bytes(line("the other home"))
    (tmp_path / "odd/sessions").mkdir(parents=True)
    remote.configure(
        top=f'extra_sources = ["{second}/projects", "{tmp_path}/odd/sessions",'
        f' "{remote.home}/older"]'
    )
    result = remote.send()
    # A folder that is no `projects` has no home to send, and is said, not skipped.
    assert result.code == NO
    assert "sessions" in result.out
    assert f"{remote.home}/older" in result.out
    assert (remote.box / "keep/.claude_v2" / SESSION).read_bytes() == line("the other home")
    assert remote.kept() == GOOD


def test_a_name_with_accents_and_signs_arrives(remote: Remote) -> None:
    odd = f"{PROJECT}/memory/caf\u00e9 [1] * $(id) #?.md"
    remote.write(odd, b"odd")
    assert remote.send().code == YES
    assert remote.kept()[odd] == b"odd"


# --- off, and not now ------------------------------------------------------------------


def test_with_no_server_named_nothing_is_sent(remote: Remote) -> None:
    remote.config.write_text("")
    result = remote.send()
    assert result.code == OFF
    assert "off" in result.err
    assert remote.calls() == []
    assert not remote.root.exists()


def test_a_table_that_cannot_be_used_is_a_failed_try(remote: Remote) -> None:
    remote.config.write_text('[send]\nto = "box"\n')
    result = remote.send()
    assert result.code == CANNOT_TELL
    assert "[send]" in result.out
    assert remote.calls() == []
    assert remote.state()["silent_since"]


def around_now() -> str:
    hour = datetime.now().hour
    return f'not_between = "{(hour - 1) % 24:02}:00-{(hour + 2) % 24:02}:00"'


def test_in_the_quiet_time_it_does_not_start_and_does_not_say_yes(remote: Remote) -> None:
    remote.configure(around_now())
    result = remote.send()
    assert result.code == CANNOT_TELL
    assert "not now" in result.out
    assert remote.calls() == []


def test_a_full_send_a_person_types_goes_at_any_time(remote: Remote) -> None:
    remote.configure(around_now())
    assert remote.send("--all").code == YES


def test_the_quiet_time_stops_a_send_between_two_batches(
    remote: Remote, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(send, "MAX_BATCH_FILES", 4)
    answers = iter([False, False, True])  # before the send, the first batch, the second

    def one_after_another(_config: object) -> bool:
        return next(answers)

    def never(_config: object) -> bool:
        return False

    monkeypatch.setattr(sending, "is_quiet", one_after_another)
    result = remote.send()
    assert result.code == CANNOT_TELL
    assert [len(listed(one)) for one in remote.lists()] == [4]
    monkeypatch.setattr(sending, "is_quiet", never)
    assert remote.send().code == YES
    assert remote.kept() == GOOD


def test_a_dry_run_counts_and_does_nothing_else(remote: Remote) -> None:
    result = remote.send("--dry-run")
    assert result.code == 0
    assert f"{len(GOOD)} files" in result.out
    assert not any(name in result.out for name in ("widget", "home"))
    assert remote.calls() == []
    assert not remote.root.exists()


def test_a_dry_run_after_a_send_changes_nothing(remote: Remote) -> None:
    remote.send()
    before = tree_snapshot(remote.root)
    assert "0 files" in remote.send("--dry-run").out
    assert f"{len(GOOD)} files" in remote.send("--dry-run", "--all").out
    assert tree_snapshot(remote.root) == before


@pytest.mark.parametrize("words", [["--wait"], ["--wait", "-1"], ["--wait", "x"], ["more"]])
def test_a_wrong_word_is_refused_before_anything_is_done(
    remote: Remote, words: list[str]
) -> None:
    assert remote.send(*words).code == 2
    assert remote.calls() == []


# --- the network and the gate fail -----------------------------------------------------

# A send of one home in one batch makes 4 calls before it asks for its receipt: the old
# receipt, the files/ folder, the files, the list.


@pytest.mark.parametrize("call", [1, 2, 3, 4])
@pytest.mark.parametrize("kind", ["away", "refuse", "full", "cut"])
def test_a_failure_at_any_step_loses_nothing(remote: Remote, call: int, kind: str) -> None:
    if call == 1 and kind != "away":
        pytest.skip("the first call only reads")
    remote.faults(f"{call} {kind}")
    result = remote.send()
    assert result.code == CANNOT_TELL
    assert result.out.startswith("CANNOT TELL. ")
    if kind == "cut" and call == 4:
        assert len(remote.lists()) == 1  # it arrived, and the sender cannot know
    else:
        assert remote.lists() == []
    assert remote.send().code == YES
    assert remote.kept() == GOOD
    assert files_in(remote.box / "clash") == []


def files_in(folder: Path) -> list[Path]:
    return [path for path in folder.rglob("*") if path.is_file()]


@pytest.mark.parametrize(
    ("kind", "said"),
    [("away", "did not answer"), ("refuse", "refused"), ("full", "no room")],
)
def test_what_went_wrong_is_said_in_plain_words(remote: Remote, kind: str, said: str) -> None:
    remote.faults(f"3 {kind}")
    assert said in remote.send().out


def test_a_server_that_does_not_answer_is_sent_nothing(remote: Remote) -> None:
    remote.faults("* away")
    assert remote.send().code == CANNOT_TELL
    assert remote.asked() == ["receipt"]


def test_a_server_that_says_something_else_is_sent_nothing(remote: Remote) -> None:
    remote.faults("1 noise")
    assert remote.send().code == CANNOT_TELL
    assert remote.asked() == ["receipt"]


def test_a_call_that_never_ends_is_stopped(
    remote: Remote, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(transport, "CALL_LIMIT", 2.0)
    remote.faults("3 hang")
    assert remote.send().code == CANNOT_TELL
    assert remote.lists() == []


def test_the_batches_before_a_failure_stand(
    remote: Remote, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(send, "MAX_BATCH_FILES", 4)
    remote.faults("6 away")  # the second batch's files
    assert remote.send().code == CANNOT_TELL
    assert [len(listed(one)) for one in remote.lists()] == [4]
    assert remote.send().code == YES
    assert remote.kept() == GOOD
    assert [len(listed(one)) for one in remote.lists()][1:] == [4, len(GOOD) - 8]


def test_no_rsync_on_the_machine_is_a_failed_try(
    remote: Remote, monkeypatch: pytest.MonkeyPatch
) -> None:
    (remote.world / "bin/rsync").rename(remote.world / "rsync-away")
    monkeypatch.setenv("PATH", str(remote.world / "bin"))
    assert remote.send().code == CANNOT_TELL
    assert remote.lists() == []


# --- the relay -------------------------------------------------------------------------


def relay(*words: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "cc_warehouse.ssh_relay", *words],
        capture_output=True, text=True, input="",
    )


def test_the_relay_changes_one_word_and_drops_none(remote: Remote) -> None:
    relay("-o", "BatchMode=yes", "box", "rsync", "--server", "-r", "--relative", "--odd=1",
          "--relatives", ".", "drop/x/")
    assert remote.asked() == ["rsync --server -r -R --odd=1 --relatives . drop/x/"]


def test_a_refusal_comes_back_through_the_relay(remote: Remote) -> None:
    done = relay("box", "rsync", "--server", "-t", ".", "keep/x")
    assert done.returncode == 1
    assert "ccw-drop-gate: refused: " in done.stderr


# --- files that change under it --------------------------------------------------------


def test_a_file_gone_before_the_copy_is_left_out(
    remote: Remote, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = remote.home / SESSION
    when_asked(monkeypatch, transport, "pick", lambda: path.rename(tmp_path / "gone"))
    result = remote.send()
    assert result.code == YES
    assert send.GONE in result.out
    assert f".claude/{SESSION}" not in listed(remote.lists()[0])


def test_a_file_gone_during_the_copy_is_taken_off_the_list(
    remote: Remote, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Looked at, then gone before rsync came to it: rsync ends with 23."""
    path = remote.home / SESSION
    real = transport.pick

    def pick(home: send.Home, files: Sequence[send.Listed]) -> object:
        found = real(home, files)
        if path.exists():
            path.rename(tmp_path / "gone")
        return found

    monkeypatch.setattr(transport, "pick", pick)
    result = remote.send()
    assert result.code == YES
    assert f".claude/{SESSION}" not in listed(remote.lists()[0])


def test_a_file_swapped_for_a_link_is_not_followed(
    remote: Remote, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    folder = remote.home / PROJECT / "memory"
    (tmp_path / "private").mkdir()
    (tmp_path / "private/MEMORY.md").write_bytes(b"private")

    def swap() -> None:
        folder.rename(tmp_path / "moved")
        folder.symlink_to(tmp_path / "private")

    when_asked(monkeypatch, transport, "pick", swap)
    remote.send()
    assert not [path for path in files_in(remote.box) if path.read_bytes() == b"private"]


def test_a_session_still_being_written_goes_on_the_next_day(remote: Remote) -> None:
    grow = f"cat '{remote.home / 'todos'}'/*.json >> '{remote.home / SESSION}'"
    remote.faults(f"2 run {grow}")
    assert remote.send().code == YES
    assert remote.kept()[SESSION] == line("hello")
    assert remote.send().code == YES
    assert remote.kept()[SESSION] == line("hello") + b"[]"


def test_a_name_too_long_for_the_server_does_not_stop_the_rest(
    remote: Remote, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a Mac a name may hold 255 letters, and more bytes than a server takes."""
    monkeypatch.setattr(transport, "LONGEST_NAME", 100)
    rel = f"{PROJECT}/memory/{"n" * 101}"
    remote.write(rel, b"x")
    result = remote.send()
    assert result.code == YES
    assert send.LONG_NAME in result.out
    assert remote.kept() == GOOD


def test_files_rsync_could_not_send_come_back_as_a_no(remote: Remote) -> None:
    """Exit 23 with every file still here: the list goes, and the server says."""
    remote.faults("3 part")
    result = remote.send()
    assert result.code == NO
    assert SESSION in result.out
    assert remote.send().code == YES
    assert remote.kept() == GOOD


# --- the answer ------------------------------------------------------------------------


def test_no_receipt_is_not_a_yes(remote: Remote, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [0.0]

    def pause(seconds: float) -> None:
        clock[0] += seconds

    monkeypatch.setattr(sending, "pause", pause)
    monkeypatch.setattr(sending, "clock", lambda: clock[0])
    result = remote.send("--wait", "5")
    assert result.code == CANNOT_TELL
    assert 300 <= clock[0] < 400


def test_it_can_send_and_not_wait(remote: Remote) -> None:
    assert remote.send("--wait", "0").code == CANNOT_TELL
    assert remote.pauses == 0
    assert remote.asked().count("receipt") == 2


def test_a_late_receipt_is_read_by_the_next_send(remote: Remote) -> None:
    remote.send("--wait", "0")
    assert remote.send().code == YES
    assert [len(listed(one)) for one in remote.lists()] == [len(GOOD), 0]


def damage(remote: Remote) -> None:
    (path,) = remote.box.glob(f"drop/*/files/.claude/{SESSION}")
    path.write_bytes(b"x" * path.stat().st_size)


def test_a_damaged_file_is_a_no_with_its_name(
    remote: Remote, monkeypatch: pytest.MonkeyPatch
) -> None:
    when_asked(monkeypatch, sending, "pause", lambda: damage(remote))
    result = remote.send()
    assert result.code == NO
    assert result.out.startswith("NO. 1 file")
    assert SESSION in result.out
    assert intake.DAMAGED in result.out
    assert remote.send().code == YES
    assert remote.kept() == GOOD


def test_a_yes_covers_the_batches_sent_before_it(
    remote: Remote, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session's end sent a file and did not wait. It arrived damaged. The next send
    has nothing new, and must not say yes."""
    remote.send("--wait", "0")
    when_asked(monkeypatch, sending, "pause", lambda: damage(remote))
    result = remote.send()
    assert result.code == NO
    assert SESSION in result.out


def test_a_damaged_file_that_is_gone_since_is_still_told_once(
    remote: Remote, tmp_path: Path
) -> None:
    """Its batch had its receipt before anyone asked, and the file is not here to list."""
    remote.send("--wait", "0")
    damage(remote)
    intake.take(remote.box)
    (remote.home / SESSION).rename(tmp_path / "gone")
    result = remote.send()
    assert result.code == NO
    assert SESSION in result.out
    assert remote.send().code == YES


def test_a_batch_nobody_answered_for_two_days_is_told_too(
    remote: Remote, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    remote.send("--wait", "0")
    for path in remote.box.glob("drop/*"):
        path.rename(tmp_path / path.name)  # it never reached the server's hands
    (remote.home / SESSION).rename(tmp_path / "gone")
    at = send.now() + 48 * 3600
    monkeypatch.setattr(send, "now", lambda: at)
    result = remote.send()
    assert result.code == NO
    assert SESSION in result.out
    assert result.out.startswith("NO. 1 file ")


def test_a_note_that_cannot_be_read_back_is_no_yes(
    remote: Remote, monkeypatch: pytest.MonkeyPatch
) -> None:
    def nothing(_root: Path) -> dict[str, str]:
        return {}

    monkeypatch.setattr(send, "waiting", nothing)
    assert remote.send("--wait", "0").code == CANNOT_TELL


def test_a_home_that_cannot_be_entered_is_no_yes(remote: Remote) -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads everything")
    remote.home.chmod(0)
    try:
        assert remote.send("--dry-run").code == YES
        assert remote.send("--all").code == NO
    finally:
        remote.home.chmod(0o700)


def test_more_names_than_it_shows_are_all_in_a_file(
    remote: Remote, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sending, "NAMES_SHOWN", 2)

    def lose_all() -> None:
        for path in remote.box.glob("drop/*/files/.claude"):
            path.rename(path.with_name("elsewhere"))

    when_asked(monkeypatch, sending, "pause", lose_all)
    result = remote.send()
    assert result.code == NO
    assert sending.NAMES_FILE in result.out
    assert SESSION in (remote.root / sending.NAMES_FILE).read_text()


def test_wait_is_taken_with_an_equals_sign_too(remote: Remote) -> None:
    assert remote.send("--wait=0").code == CANNOT_TELL
    assert remote.pauses == 0


def test_a_receipt_for_another_list_is_no_answer(
    remote: Remote, monkeypatch: pytest.MonkeyPatch
) -> None:
    def forged(_seconds: float) -> None:
        batch = remote.lists()[-1]["batch"]
        rows: list[Row] = [
            {"batch": batch, "list_sha256": "0" * 64, "ok": True, "files": []},
            {"batch": "batch-20200101T000000000000Z-aaaaaa", "list_sha256": "0" * 64,
             "ok": True, "files": []},
        ]
        (remote.box / "receipt.json").write_text(json.dumps({"receipts": rows}))
        clock[0] += 60

    clock = [0.0]
    monkeypatch.setattr(sending, "pause", forged)
    monkeypatch.setattr(sending, "clock", lambda: clock[0])
    assert remote.send("--wait", "3").code == CANNOT_TELL


def test_a_list_the_server_could_not_use_is_a_no(
    remote: Remote, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(send, "FORMAT", 2)
    when_asked(monkeypatch, sending, "pause", lambda: monkeypatch.setattr(send, "FORMAT", 1))
    result = remote.send()
    assert result.code == NO
    assert "could not be used" in result.out


def test_the_server_going_away_while_it_waits_is_not_the_end(remote: Remote) -> None:
    remote.faults("5 away")
    assert remote.send().code == YES


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
def test_a_folder_that_could_not_be_read_is_never_a_yes(remote: Remote) -> None:
    folder = remote.home / "file-history"
    folder.chmod(0)
    try:
        result = remote.send()
    finally:
        folder.chmod(0o700)
    assert result.code == NO
    assert send.UNREADABLE in result.out


def test_a_home_that_is_not_there_is_never_a_yes(remote: Remote, tmp_path: Path) -> None:
    remote.configure(top=f'extra_sources = ["{tmp_path}/away/.claude_v2/projects"]')
    assert remote.send().code == NO


def test_what_was_left_out_is_counted_by_its_reason(remote: Remote) -> None:
    remote.write(f"{PROJECT}/.env", b"secret")
    (remote.home / "projects/a-link").symlink_to(remote.home)
    result = remote.send()
    assert result.code == YES
    assert f"1 {send.REFUSED_NAME}" in result.out
    assert f"1 {send.LINK}" in result.out


def test_another_send_running_is_not_a_yes(
    remote: Remote, monkeypatch: pytest.MonkeyPatch
) -> None:
    from conftest import lock_held_elsewhere

    monkeypatch.setattr(sending, "LOCK_WAIT", 0.0)
    with lock_held_elsewhere(remote.root, send.LOCK):
        result = remote.send()
    assert result.code == CANNOT_TELL
    assert "another send" in result.out


def test_a_sweep_and_a_send_do_not_wait_for_each_other(remote: Remote) -> None:
    from conftest import lock_held_elsewhere

    with lock_held_elsewhere(remote.root, "sweep"):
        assert remote.send().code == YES


def test_the_lock_is_not_held_while_it_waits_for_the_receipt(
    remote: Remote, monkeypatch: pytest.MonkeyPatch
) -> None:
    held: list[bool] = []

    def pause(_seconds: float) -> None:
        from cc_warehouse import store

        held.append(store.lock_is_held(remote.root, send.LOCK))
        intake.take(remote.box)

    monkeypatch.setattr(sending, "pause", pause)
    assert remote.send().code == YES
    assert held == [False]


def test_a_killed_send_loses_nothing(remote: Remote, ccw_env: dict[str, str]) -> None:
    env = {**ccw_env, "PATH": os.environ["PATH"], "PYTHONPATH": os.environ["PYTHONPATH"],
           "CCW_STAND_IN": str(remote.world)}
    remote.faults("3 hang")
    running = subprocess.Popen([sys.executable, "-m", "cc_warehouse", "send"], env=env,
                               stdout=subprocess.DEVNULL, start_new_session=True)
    try:
        for _ in range(600):
            if len(remote.calls()) >= 3:
                break
            subprocess.run(["sleep", "0.05"], check=True)
        assert len(remote.calls()) == 3
    finally:
        os.killpg(running.pid, 9)
        running.wait()
    assert remote.lists() == []
    assert remote.send().code == YES
    assert remote.kept() == GOOD
