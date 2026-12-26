"""Oracle tests: what a send tells: its state, one line in `ccw doctor`, and one alert
when the server has confirmed nothing for 36 hours (#11540, stage 2)."""

import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
import remote_world
from remote_world import Remote, when_asked
from test_send_batch import PROJECT

from cc_warehouse import intake, notify, send, sending
from conftest import run_cli

HOUR = 3600.0
NOTHING_FOR_36_HOURS = "The server has confirmed nothing for 36 hours."


@pytest.fixture()
def remote(
    ccw_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Remote:
    return remote_world.make(ccw_env, tmp_path, monkeypatch)


class Clock:
    def __init__(self, patch: pytest.MonkeyPatch) -> None:
        self.at = send.now()
        patch.setattr(send, "now", lambda: self.at)

    def later(self, hours: float) -> None:
        self.at += hours * HOUR


@pytest.fixture()
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return Clock(monkeypatch)


# --- the alert -------------------------------------------------------------------------


def test_one_alert_when_the_server_says_nothing_for_36_hours(
    remote: Remote, clock: Clock
) -> None:
    remote.send()
    remote.faults("* away")
    for _ in range(4):  # silent since the first of these
        clock.later(11)
        remote.send()
    assert remote.alerts == []
    clock.later(11)
    remote.send()
    assert [message for _, message in remote.alerts] == [NOTHING_FOR_36_HOURS]
    clock.later(24)
    remote.send()
    assert len(remote.alerts) == 1


def test_a_yes_ends_the_silence_and_a_new_one_alerts_again(
    remote: Remote, clock: Clock
) -> None:
    remote.faults("* away")
    for _ in range(3):
        remote.send()
        clock.later(20)
    assert len(remote.alerts) == 1
    (remote.world / "faults").write_text("")
    assert remote.send().code == 0
    assert remote.state()["silent_since"] is None
    remote.faults("* away")
    for _ in range(3):
        clock.later(20)
        remote.send()
    assert len(remote.alerts) == 2


def test_a_server_that_takes_nothing_in_is_silent_too(remote: Remote, clock: Clock) -> None:
    """It answers with its old receipt for ever: that confirms nothing."""
    assert remote.send().code == 0
    for _ in range(3):
        clock.later(20)
        remote.send("--wait", "0")
    assert len(remote.alerts) == 1


def test_a_machine_that_was_off_does_not_alert(remote: Remote, clock: Clock) -> None:
    remote.send("--wait", "0")
    intake.take(remote.box)
    clock.later(72)
    remote.faults("1 away")  # switched on, and the network is not up yet
    remote.send("--wait", "0")
    remote.send()
    assert remote.alerts == []


def test_two_tries_before_the_network_is_up_do_not_alert(remote: Remote, clock: Clock) -> None:
    remote.send()
    clock.later(1)
    remote.write(f"{PROJECT}/memory/new.md", b"new")
    remote.send("--wait", "0")  # nothing confirmed since; then the machine is off
    clock.later(60)
    remote.faults("* away")
    for _ in range(2):
        remote.send()
        clock.later(0.1)
    assert remote.alerts == []


def test_a_table_that_cannot_be_used_alerts_too(remote: Remote, clock: Clock) -> None:
    remote.config.write_text("[send]\nto = 5\n")
    for _ in range(3):
        remote.send()
        clock.later(20)
    assert len(remote.alerts) == 1


def test_a_config_file_that_cannot_be_read_alerts_too(remote: Remote, clock: Clock) -> None:
    remote.send()
    remote.config.write_text("[send\nto = 5\n")
    for _ in range(3):
        clock.later(20)
        assert remote.send().code == 3
    assert len(remote.alerts) == 1
    assert "sending is stopped" in send_lines(doctor()[1])[0]


def test_a_config_file_that_cannot_be_read_is_nothing_where_nothing_was_sent(
    remote: Remote,
) -> None:
    remote.config.write_text("[send\n")
    assert remote.send().code == 2
    assert not (remote.root / sending.STATE_FILE).exists()


def test_an_alert_goes_to_the_webhooks_too(
    remote: Remote, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    told: list[str | None] = []

    def report(_config: object, event: notify.NotifyEvent) -> None:
        told.append(event.message)

    monkeypatch.setattr(notify, "report", report)
    remote.faults("* away")
    for _ in range(3):
        remote.send()
        clock.later(20)
    assert told == [NOTHING_FOR_36_HOURS]


def test_sending_switched_off_never_alerts(remote: Remote, clock: Clock) -> None:
    remote.faults("* away")
    remote.send()
    remote.config.write_text("")
    clock.later(48)
    remote.send()
    assert remote.alerts == []


def test_a_login_file_the_server_refused_alerts_at_once(
    remote: Remote, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The machine's own check should have left it out."""
    remote.write(f"{PROJECT}/auth.json", b"{}")
    real = send.refusal

    def allowed(_path: str) -> None:
        return None

    monkeypatch.setattr(send, "refusal", allowed)
    when_asked(monkeypatch, sending, "pause", lambda: monkeypatch.setattr(send, "refusal", real))
    result = remote.send()
    assert result.code == 1
    (alert,) = remote.alerts
    assert "login" in alert[1]


def test_no_alert_and_no_state_names_a_place(
    remote: Remote, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sending, "GATHER_SECONDS", 0.0)
    remote.write(f"{PROJECT}/auth.json", b"{}")
    for _ in range(3):
        remote.faults("3 away")
        remote.send("--wait", "0")
        clock.later(20)
    assert remote.alerts
    told = json.dumps([remote.alerts, remote.state()])
    for private in ("box.example", "/keys", str(remote.home), "widget", "alice", "auth.json"):
        assert private not in told


def test_the_reason_is_in_the_log_of_this_machine(remote: Remote) -> None:
    remote.faults("1 away")
    remote.send()
    rows = [json.loads(row) for row in (remote.root / "logs/capture.jsonl").open()]
    (row,) = [row for row in rows if row["status"] == "send-failed"]
    assert "Operation timed out" in row["message"]


def test_a_damaged_state_is_no_reason_to_stop(remote: Remote) -> None:
    remote.root.mkdir(parents=True, exist_ok=True)
    (remote.root / sending.STATE_FILE).write_bytes(b"[1")
    assert remote.send().code == 0
    assert remote.state()["silent_since"] is None


def test_a_disk_that_cannot_hold_the_state_still_answers(
    remote: Remote, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.geteuid() == 0:
        pytest.skip("root writes everywhere")
    remote.root.mkdir(parents=True)
    remote.root.chmod(0o500)
    try:
        result = remote.send()
    finally:
        remote.root.chmod(0o700)
    assert result.code == 3


# --- doctor ----------------------------------------------------------------------------


def doctor() -> tuple[int, list[str]]:
    result = run_cli(["doctor"])
    return result.code, result.out.splitlines()


def send_lines(lines: list[str]) -> list[str]:
    return [one for one in lines if one.split()[:1] == ["send"] or one.split()[1:2] == ["send"]]


def test_doctor_says_nothing_about_a_send_that_is_off(remote: Remote) -> None:
    remote.config.write_text("")
    assert send_lines(doctor()[1]) == []


def test_only_the_one_line_is_new_and_it_never_blocks(remote: Remote) -> None:
    remote.config.write_text("")
    code, without = doctor()
    remote.configure()

    def broken() -> None:
        remote.config.write_text("[send]\nto = 5\n")

    said: list[bool] = []
    for prepare in (lambda: None, lambda: remote.faults("* away"), broken):
        prepare()
        remote.send()
        now_code, now_lines = doctor()
        (one,) = send_lines(now_lines)
        assert not one.lstrip().startswith("FAIL")
        said.append("sending is stopped" in one)
        assert now_code == code
        kinds = [line.split()[:2] for line in now_lines if line != one]
        assert kinds == [line.split()[:2] for line in without]
    assert said == [False, False, True]


def test_doctor_says_when_the_server_last_said_yes(remote: Remote, clock: Clock) -> None:
    remote.send("--all")
    clock.at = datetime.now(UTC).timestamp()
    (one,) = send_lines(doctor()[1])
    assert "last yes" in one
    assert "session" not in one


def test_doctor_says_that_session_ends_wait_for_a_full_yes(remote: Remote) -> None:
    waits = "a session's end sends nothing until one `ccw send --all` has had a yes"
    assert waits in send_lines(doctor()[1])[0]
    remote.send()
    assert waits in send_lines(doctor()[1])[0]
    remote.send("--all")
    assert waits not in send_lines(doctor()[1])[0]


def test_a_late_yes_to_a_full_send_counts_as_one(remote: Remote) -> None:
    """The first full send may outlast its wait."""
    assert remote.send("--all", "--wait", "0").code == 3
    assert remote.send().code == 0
    assert remote.state()["last_full_yes"] is not None


def test_a_sessions_end_keeps_what_the_server_does_not_hold(
    remote: Remote, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sending, "GATHER_SECONDS", 0.0)
    remote.send("--all")
    remote.write(f"{PROJECT}/memory/new.md", b"new")
    remote.send("--wait", "0")
    for path in remote.box.glob("drop/*/files/.claude"):
        path.rename(path.with_name("elsewhere"))
    intake.take(remote.box)
    remote.send("--after-session")
    (one,) = send_lines(doctor()[1])
    assert "1 file not held" in one


def test_doctor_says_how_long_the_server_has_been_silent(remote: Remote, clock: Clock) -> None:
    remote.send("--all")
    clock.at -= 40 * HOUR
    remote.faults("* away")
    remote.send()
    clock.at += 40 * HOUR
    (one,) = send_lines(doctor()[1])
    assert "nothing confirmed for 40 h" in one


def test_doctor_says_when_the_last_answer_was_no(
    remote: Remote, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote.faults("3 part")
    assert remote.send().code == 1
    (one,) = send_lines(doctor()[1])
    assert "not held" in one


def test_doctor_names_a_table_that_cannot_be_used(remote: Remote) -> None:
    remote.config.write_text('[send]\nto = "box"\n')
    (one,) = send_lines(doctor()[1])
    assert "sending is stopped" in one

