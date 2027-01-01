"""Oracle tests: `ccw doctor` on a machine that only sends. It is well when the server said
yes lately, says what is true when it did not, and asks nobody (#11540, stage 3)."""

import json
import os
import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import pytest
import send_only_world
from send_only_world import HOUR, UUIDS, Clock, SendOnly
from test_doctor_external_contract import (
    _sed_uncaptured_count,  # pyright: ignore[reportPrivateUsage]
)

from cc_warehouse import sending, sweep
from conftest import run_cli


@pytest.fixture()
def world(
    ccw_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> SendOnly:
    made = send_only_world.make(ccw_env, tmp_path, monkeypatch)
    made.hook()
    return made


@pytest.fixture()
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return Clock(monkeypatch)


def said(code: int) -> str:
    done = run_cli(["doctor"])
    assert done.code == code, done.out + done.err
    assert done.err == ""
    return done.out


def of(report: str, name: str) -> str:
    (row,) = [one for one in report.splitlines() if re.match(rf"  (ok |FAIL|   ) {name} ", one)]
    return row


def set_state(world: SendOnly, **values: object) -> None:
    path = world.remote.root / sending.STATE_FILE
    path.write_text(json.dumps({**world.remote.state(), **values}))


# --- well, and not well ----------------------------------------------------------------


def test_it_is_well_after_a_yes_and_asks_nobody(
    world: SendOnly, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert world.remote.send().code == 0
    clock.later(35)
    calls = len(world.remote.calls())
    before = {path: path.stat().st_mtime_ns for path in world.remote.root.rglob("*")}

    def never(*_args: object, **_more: object) -> object:
        raise AssertionError("doctor started a program")

    monkeypatch.setattr(subprocess, "run", never)
    monkeypatch.setattr(subprocess, "Popen", never)
    report = said(0)
    assert "35 h ago" in of(report, "send")
    assert len(world.remote.calls()) == calls
    assert {path: path.stat().st_mtime_ns for path in world.remote.root.rglob("*")} == before


def test_it_does_not_look_at_the_old_archive(world: SendOnly) -> None:
    world.remote.send()
    for path in sorted(world.old.rglob("*"), reverse=True):
        path.unlink()
    world.old.rmdir()
    report = said(0)
    assert "ccw health" in of(report, "archive root")
    for gone in ("fired", "sweep", "desync", "unreadable", "companions", "dispatch"):
        assert not re.search(rf"^  .{{4}}{gone} ", report, re.M), gone


def test_no_yes_ever_is_a_failure(world: SendOnly) -> None:
    assert "FAIL" in of(said(1), "send")
    assert "ccw send" in of(said(1), "send")


def test_a_damaged_state_is_no_yes(world: SendOnly) -> None:
    world.remote.send()
    (world.remote.root / sending.STATE_FILE).write_text("{")
    assert "FAIL" in of(said(1), "send")


def test_a_server_that_said_no_is_a_failure_at_once(world: SendOnly) -> None:
    world.remote.send()
    set_state(world, not_held=2)
    row = of(said(1), "send")
    assert "FAIL" in row and "2 files not held" in row


def test_a_yes_from_the_future_is_not_a_yes(world: SendOnly, clock: Clock) -> None:
    world.remote.send()
    set_state(world, last_yes=clock.at + 5 * HOUR)
    row = of(said(1), "send")
    assert "FAIL" in row and "clock" in row


def test_36_hours_of_tries_with_no_yes_is_a_failure(world: SendOnly, clock: Clock) -> None:
    world.remote.send()
    world.remote.faults("* away")
    for _ in range(3):
        clock.later(11.5)
        world.remote.send()
    said(0)
    clock.later(2)
    row = of(said(1), "send")
    assert "FAIL" in row and "ccw send" in row
    (world.remote.world / "faults").unlink()
    world.remote.send()
    said(0)


def test_session_ends_alone_do_not_hide_a_daily_send_that_stopped(
    world: SendOnly, clock: Clock
) -> None:
    """A session's end never waits for the yes, so only the daily send brings one."""
    world.remote.send("--all")
    for uuid in UUIDS[:4]:
        clock.later(10)
        world.session(uuid)
        world.remote.send("--after-session")
    assert "FAIL" in of(said(1), "send")


# --- a machine that was off ------------------------------------------------------------


def test_a_machine_just_woken_is_given_its_chance(world: SendOnly, clock: Clock) -> None:
    world.remote.send()
    world.session(UUIDS[0], at=clock.at + 10 * HOUR)
    clock.later(96)
    row = of(said(0), "send")
    assert "ok" in row and "nothing was tried" in row
    world.remote.faults("* away")  # the network is not up yet
    world.remote.send()
    said(0)
    clock.later(35)
    world.remote.send()
    said(0)
    clock.later(2)
    said(1)


def test_a_night_off_that_ran_over_the_daily_send_is_not_a_failure(
    world: SendOnly, clock: Clock
) -> None:
    """The last end at 11 PM, the yes that morning, and the machine on again 33 h later."""
    world.remote.send("--all")
    clock.later(14)
    world.remote.send("--after-session")
    clock.later(33)
    said(0)


def test_a_machine_that_is_off_every_other_day_cannot_put_it_off_for_ever(
    world: SendOnly, clock: Clock
) -> None:
    world.remote.send()
    world.remote.faults("* away")
    for _ in range(3):
        clock.later(48)
        world.remote.send()
    said(1)


def test_a_timer_that_died_is_found_once_the_machine_was_in_use(
    world: SendOnly, clock: Clock
) -> None:
    world.remote.send()
    world.session(UUIDS[0], at=clock.at + 50 * HOUR)
    clock.later(51)
    said(0)  # that session may still be going on
    clock.later(2)
    row = of(said(1), "send")
    assert "FAIL" in row and "nothing was tried" in row


# --- how many wait ---------------------------------------------------------------------


def test_it_says_how_many_sessions_wait(world: SendOnly, clock: Clock) -> None:
    world.remote.send()
    assert "Uncaptured: 0 session(s)" in said(0)
    world.session(UUIDS[0])
    world.session(UUIDS[1])
    report = said(0)
    assert "Uncaptured: 2 session(s)" in report
    assert _sed_uncaptured_count(report) == "2"
    world.remote.send("--wait", "0")  # sent, and no receipt yet
    assert "Uncaptured: 2 session(s)" in said(0)
    world.remote.send()
    assert "Uncaptured: 0 session(s)" in said(0)


def test_it_says_how_long_the_oldest_has_waited(world: SendOnly, clock: Clock) -> None:
    """18 fresh ones and 18 stuck ones must not read the same."""
    world.remote.send()
    world.session(UUIDS[0], at=clock.at - 1 * HOUR)
    world.session(UUIDS[1], at=clock.at - 9 * HOUR)
    assert "the oldest last changed 9 h ago" in of(said(0), "uncaptured")


def test_a_session_that_went_on_waits_again(world: SendOnly) -> None:
    path = world.session(UUIDS[0])
    world.remote.send()
    with path.open("ab") as more:
        more.write(b'{"type":"x"}\n')
    assert "Uncaptured: 1 session(s)" in said(0)


def test_every_home_is_counted(world: SendOnly, tmp_path: Path) -> None:
    other = tmp_path / "second-home/projects/-p"
    other.mkdir(parents=True)
    (other / f"{UUIDS[0]}.jsonl").write_bytes(send_only_world.talk(UUIDS[0]))
    world.configure(top=f'extra_sources = ["{other.parent}"]')
    world.remote.send()
    (other / f"{UUIDS[1]}.jsonl").write_bytes(send_only_world.talk(UUIDS[1]))
    assert "Uncaptured: 1 session(s)" in said(0)


def test_with_no_note_every_session_waits_and_it_says_so(world: SendOnly) -> None:
    world.session(UUIDS[0])
    world.remote.send()
    (world.remote.root / "sent.json").write_text("{")
    report = said(0)
    assert re.search(r"Uncaptured: \d+ session", report)
    assert "cannot be told" in of(report, "overdue")


def test_a_projects_folder_that_is_a_link_is_overdue(
    world: SendOnly, clock: Clock, tmp_path: Path
) -> None:
    """A send never follows a link, and says yes to the rest."""
    world.session(UUIDS[0])
    projects = world.remote.home / "projects"
    projects.rename(tmp_path / "moved")
    projects.symlink_to(tmp_path / "moved")
    world.remote.write("history.jsonl", b'{"display":"x"}\n')
    clock.later(3)
    world.remote.send()
    assert "FAIL" in of(said(1), "overdue")


def test_a_session_the_yes_did_not_cover_is_overdue(world: SendOnly, clock: Clock) -> None:
    world.remote.write("projects/-home-alice-widget/bad\x01name.jsonl", b"{}\n")
    world.remote.send()
    said(0)  # as new as the yes itself
    clock.later(3)
    world.remote.send()
    row = of(said(1), "overdue")
    assert "FAIL" in row and "1 session" in row
    assert "\x01" not in row


def test_a_long_send_does_not_make_a_session_that_ended_during_it_overdue(
    world: SendOnly, clock: Clock
) -> None:
    """The first full send ran for hours: its yes says nothing of what came after its list."""
    world.remote.send()
    clock.later(3)
    set_state(world, last_yes=clock.at)
    world.session(UUIDS[0], at=clock.at - 2 * HOUR)
    assert "nothing overdue" in said(0)


def test_a_project_folder_that_was_renamed_is_not_overdue(
    world: SendOnly, clock: Clock
) -> None:
    world.session(UUIDS[0])
    world.remote.send()
    folder = world.remote.home / "projects/-home-alice-widget"
    folder.rename(folder.with_name("-home-alice-gadget"))
    clock.later(3)
    set_state(world, last_yes=clock.at, yes_from=clock.at)
    report = said(0)
    assert "Uncaptured: 0 session(s)" in report
    assert "nothing overdue" in report


def test_the_hook_is_still_asked_for(world: SendOnly) -> None:
    world.remote.send()
    (world.remote.home / "settings.json").unlink()
    assert "FAIL" in of(said(1), "hook")


# --- the heartbeat ---------------------------------------------------------------------


def beat(world: SendOnly) -> dict[str, object]:
    path = world.remote.root / sweep.HEARTBEAT_LOCAL
    return cast("dict[str, object]", json.loads(path.read_bytes()))


def stamp(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).isoformat()


def test_a_yes_keeps_the_heartbeat_alive(world: SendOnly, clock: Clock) -> None:
    world.remote.send()
    row = beat(world)
    assert (row["share"], row["share_written_at"], row["at"]) == (
        "written", stamp(clock.at), stamp(clock.at),
    )
    assert row["archive_root"]
    assert {"machine", "ccw_version", "items", "stored", "failed"} <= row.keys()


def test_it_is_not_written_again_for_half_a_day(world: SendOnly, clock: Clock) -> None:
    """A job that starts when the file changes, and sends, would start itself for ever."""
    world.remote.send()
    first = beat(world)
    clock.later(11)
    world.remote.send()
    assert beat(world) == first
    clock.later(2)
    world.remote.send()
    assert beat(world)["share_written_at"] == stamp(clock.at)


@pytest.mark.parametrize("what", ["damaged", "future"])
def test_a_heartbeat_that_says_nothing_is_written_again(
    world: SendOnly, clock: Clock, what: str
) -> None:
    path = world.remote.root / sweep.HEARTBEAT_LOCAL
    path.parent.mkdir(exist_ok=True)
    future = json.dumps({"share": "written", "share_written_at": stamp(clock.at + 99 * HOUR)})
    path.write_text("{" if what == "damaged" else future)
    world.remote.send()
    assert beat(world)["share_written_at"] == stamp(clock.at)


def test_no_yes_writes_no_heartbeat(world: SendOnly) -> None:
    world.remote.faults("* away")
    world.remote.send()
    assert not (world.remote.root / sweep.HEARTBEAT_LOCAL).exists()


def test_without_the_setting_a_send_leaves_the_heartbeat_alone(world: SendOnly) -> None:
    world.configure(only="")
    assert world.remote.send().code == 0
    assert not (world.remote.root / sweep.HEARTBEAT_LOCAL).exists()


def test_after_the_way_back_a_send_does_not_count_as_a_write_to_the_share(
    world: SendOnly, clock: Clock
) -> None:
    world.configure(only="")
    assert run_cli(["sweep", "--quiet"]).code == 0
    real = beat(world)["share_written_at"]
    path = world.remote.root / sweep.HEARTBEAT_LOCAL
    world.configure()
    clock.later(40)
    world.remote.send()
    assert beat(world)["share_written_at"] == stamp(clock.at)
    world.configure(only="")
    from cc_warehouse.config import load_config

    (world.old / "_archive-root.json").unlink()
    sweep.write_heartbeat(load_config(), items=0, stored=0, failed=0, unfiled=None)
    assert json.loads(path.read_bytes())["share_written_at"] == real


def test_ccw_watch_gets_its_answer_from_it(world: SendOnly, clock: Clock) -> None:
    """The rules its reader applies (dotfiles' ccw-watch, read 1 Jan 2027)."""
    world.remote.send()
    row = beat(world)
    assert "archive_root" not in row or row["archive_root"]
    assert row["share"] in ("written", "unreachable")
    at = datetime.fromisoformat(str(row["share_written_at"]))
    assert at.tzinfo is not None and abs(at.timestamp() - clock.at) < 1


def test_a_config_that_cannot_be_read_is_not_taken_for_well(world: SendOnly) -> None:
    """Then nothing says that this machine only sends, and nothing is sent."""
    assert world.remote.send().code == 0
    good = world.remote.config.read_text()
    world.remote.config.write_text(good + "[send\n")
    row = of(said(1), "send only")
    assert "FAIL" in row and "cannot be read" in row
    world.remote.config.write_text(good)
    said(0)


# --- with the setting absent -----------------------------------------------------------


def test_without_the_setting_doctor_has_todays_lines(world: SendOnly) -> None:
    world.configure(only="", ask="")
    os.environ.pop("CCW_SKIP_HOOK", None)
    run_cli(["sweep", "--quiet"])
    report = run_cli(["doctor"]).out
    names = [row[6:17].strip() for row in report.splitlines() if row.startswith("  ")]
    assert names == [
        "reachable", "hook", "fired", "uncaptured", "overdue", "sweep", "repair", "archive",
        "dispatch", "hook runs", "desync", "unreadable", "sidecars", "history", "prompts",
        "companions", "reconcile", "archive roo", "install", "send", "locks", "config",
    ]
    assert "send_only" not in report and "send only" not in report
