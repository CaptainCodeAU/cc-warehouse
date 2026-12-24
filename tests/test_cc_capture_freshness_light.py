"""Oracle tests: the SessionStart check is light (engage #12800, 24 Dec 2026).

Gavin's Mac spent 93.7% of a core on `ccw doctor` because every session start
and every compaction ran one, at normal priority: 354 runs by 3 PM on 24 Dec.
Two rules here: the doctor child runs at the lowest priority, and a recent GOOD
verdict stands for `_REUSE_OK_S` instead of being asked for again. Nothing but
a good verdict is ever reused, so a failure is re-checked at every start.
"""

import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType

import pytest
from test_cc_capture_freshness_timing import (
    Run,
    _drive,  # pyright: ignore[reportPrivateUsage]
    _log_statuses,  # pyright: ignore[reportPrivateUsage]
    _sandbox,  # pyright: ignore[reportPrivateUsage]
    _spawn,  # pyright: ignore[reportPrivateUsage]
)

from conftest import HOOKS_DIR, load_hook_module

T0 = datetime(2026, 12, 24, 1, 0, 0, tzinfo=UTC)
_TIMEOUT = subprocess.TimeoutExpired(cmd=["/fake/bin/ccw", "doctor"], timeout=45)


@pytest.fixture(autouse=True)
def scratch_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "scratch-home"))
    monkeypatch.delenv("CCW_ROOT", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)


@pytest.fixture
def freshness() -> ModuleType:
    return load_hook_module("ccw_freshness_check", "ccw-freshness-check.py")


def _doctor(rc: int, root: Path) -> subprocess.CompletedProcess[str]:
    out = (
        "  ok  uncaptured  Uncaptured: 4 session(s)\n"
        f"  ok  config      root={root} archive_root=/x zone=UTC\n"
    )
    return subprocess.CompletedProcess(["/fake/bin/ccw", "doctor"], rc, out, "")


class Machine:
    """One scratch machine driven through several session starts."""

    def __init__(
        self,
        freshness: ModuleType,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self.freshness, self.tmp = freshness, tmp_path
        self._mp, self._capsys = monkeypatch, capsys

    def start(
        self, minutes: float, doctor: int | BaseException, jobs: dict[str, int] | None = None
    ) -> Run:
        verdict = doctor if isinstance(doctor, BaseException) else _doctor(doctor, self.tmp / "wh")
        return _drive(
            self.freshness, self.tmp, self._mp, self._capsys, verdict,
            T0 + timedelta(minutes=minutes), jobs=jobs,
        )

    def hook_line(self, minutes: float, status: str) -> None:
        record = {
            "ts": (T0 + timedelta(minutes=minutes)).isoformat(timespec="seconds"),
            "source": "ccw-hook", "session": "s", "status": status, "detail": "",
        }
        with (self.tmp / "ccw-hook.log").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")


@pytest.fixture
def machine(
    freshness: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Machine:
    return Machine(freshness, tmp_path, monkeypatch, capsys)


def test_a_recent_good_verdict_is_reused(machine: Machine) -> None:
    assert machine.start(0, 0).doctor_calls == 1
    second = machine.start(10, 1)
    assert second.doctor_calls == 0
    assert second.stdout == ""
    assert _log_statuses(machine.tmp) == ["ok", "reused"]


def test_reuse_does_not_extend_itself(machine: Machine) -> None:
    """Starts every 10 minutes must not keep one old verdict alive: the age
    is measured from the real run, never from the last reuse."""
    calls = [machine.start(minutes, 0).doctor_calls for minutes in (0, 10, 20, 29, 30, 40)]
    assert calls == [1, 0, 0, 0, 1, 0]


def test_the_reuse_time_is_thirty_minutes(freshness: ModuleType) -> None:
    assert freshness._REUSE_OK_S == 30 * 60


def test_a_failure_is_never_reused(machine: Machine) -> None:
    calls = [machine.start(minutes, 1).doctor_calls for minutes in (0, 1, 2)]
    assert calls == [1, 1, 1]


def test_a_failure_after_a_good_verdict_shows_once_it_expires(machine: Machine) -> None:
    machine.start(0, 0)
    failed = machine.start(30, 1)
    assert failed.doctor_calls == 1
    assert "failed" in failed.stdout


def test_a_check_cut_off_by_its_limit_is_not_a_good_verdict(machine: Machine) -> None:
    machine.start(0, _TIMEOUT)
    assert machine.start(1, 0).doctor_calls == 1


def test_an_unanswered_check_ends_an_older_good_verdicts_reuse(machine: Machine) -> None:
    """The good verdict is still under 30 minutes old by the clock, but a later
    check started and never answered: the state is unknown, so ask again. The
    state is what a killed hook leaves: a start with no verdict after it."""
    machine.start(0, 0)
    state = machine.tmp / "state.json"
    data = json.loads(state.read_text(encoding="utf-8"))
    data["check_started_at"] = (T0 + timedelta(minutes=5)).isoformat()
    state.write_text(json.dumps(data), encoding="utf-8")
    assert machine.start(6, 0).doctor_calls == 1


@pytest.mark.parametrize("status", ["error", "capture-error"])
def test_a_capture_error_since_the_verdict_ends_the_reuse(machine: Machine, status: str) -> None:
    machine.start(0, 0)
    machine.hook_line(5, status)
    assert machine.start(6, 0).doctor_calls == 1
    assert machine.start(7, 0).doctor_calls == 0  # the newer verdict stands


def test_an_ordinary_capture_since_the_verdict_keeps_the_reuse(machine: Machine) -> None:
    machine.hook_line(-5, "error")  # before the verdict: already judged by it
    machine.start(0, 0)
    for status in ("dispatched", "started", "ok"):
        machine.hook_line(5, status)
    assert machine.start(6, 0).doctor_calls == 0


def test_a_verdict_from_the_future_is_not_reused(machine: Machine) -> None:
    machine.start(0, 0)
    assert machine.start(-60, 0).doctor_calls == 1


def test_a_lost_state_file_is_not_a_good_verdict(machine: Machine) -> None:
    machine.start(0, 0)
    (machine.tmp / "state.json").write_text("{not json", encoding="utf-8")
    assert machine.start(1, 0).doctor_calls == 1


def test_a_failing_job_is_still_seen_while_a_verdict_is_reused(machine: Machine) -> None:
    machine.start(0, 0)
    run = machine.start(5, 0, jobs={"com.captaincodeau.ccw-archive": 3})
    assert run.doctor_calls == 0
    assert "ccw-archive" in run.stdout


def test_a_repair_refusal_is_still_seen_from_the_remembered_root(machine: Machine) -> None:
    """The refusals live under the root doctor named, so a reused verdict must
    remember it rather than fall back to the default root."""
    machine.start(0, 0)
    log = machine.tmp / "wh" / "logs" / "capture.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text(
        json.dumps(
            {"at": T0.isoformat(), "status": "repair-summary", "open_refusals": 6,
             "oldest_refusal_at": T0.isoformat()}
        ) + "\n",
        encoding="utf-8",
    )
    run = machine.start(5, 0)
    assert run.doctor_calls == 0
    assert "6 archive folder(s)" in run.stdout


def test_hours_without_a_good_verdict_are_named(machine: Machine) -> None:
    """24 Dec 2026: every check timed out for hours and no start said so."""
    machine.start(0, 0)
    assert "last good capture check" not in machine.start(179, _TIMEOUT).stdout
    assert "last good capture check was 3 h 5 min ago" in machine.start(185, _TIMEOUT).stdout
    assert "last good capture check was 4 h 0 min ago" in machine.start(240, _TIMEOUT).stdout
    assert machine.start(241, 0).stdout == ""


def test_a_failure_between_does_not_reset_the_last_good_age(machine: Machine) -> None:
    machine.start(0, 0)
    machine.start(100, 1)
    assert "was 3 h 20 min ago" in machine.start(200, _TIMEOUT).stdout


def test_an_older_state_files_good_verdict_still_counts(freshness: ModuleType) -> None:
    old = {"last_verdict": "ok", "last_verdict_at": T0.isoformat()}
    assert freshness.last_good_line(old, T0 + timedelta(hours=1)) is None
    assert "4 h 0 min" in freshness.last_good_line(old, T0 + timedelta(hours=4))


def test_no_good_verdict_ever_is_said(machine: Machine) -> None:
    assert "no good capture check is on record" in machine.start(0, _TIMEOUT).stdout


def test_the_hang_limit_outlasts_the_doctor_limit(freshness: ModuleType) -> None:
    """A slow background run is not a hung one."""
    jobs = len(freshness._WATCHED_JOBS) * freshness._JOB_TIMEOUT
    assert freshness._HUNG_AFTER_S > freshness._DOCTOR_TIMEOUT + jobs


def test_the_doctor_child_runs_at_the_lowest_priority(tmp_path: Path) -> None:
    """A real process: nice 19 everywhere, and the background band on a Mac."""
    env, _ = _sandbox(tmp_path, doctor_sleep=0)
    seen = tmp_path / "priority"
    probe = (
        "import os,sys;"
        "print(os.getpriority(os.PRIO_PROCESS,0),"
        "os.getpriority(4,0) if sys.platform=='darwin' else 1)"
    )
    Path(env["CCW_BIN"]).write_text(
        f"#!/bin/sh\n'{sys.executable}' -c \"{probe}\" > '{seen}'\n"
        "echo 'Uncaptured: 1 session(s)'\n",
        encoding="utf-8",
    )
    before = os.getpriority(os.PRIO_PROCESS, 0)
    assert _spawn(env, tmp_path).wait(timeout=60) == 0
    assert seen.read_text(encoding="utf-8").split() == ["19", "1"]
    assert os.getpriority(os.PRIO_PROCESS, 0) == before


def test_a_refused_priority_change_never_stops_the_check(
    freshness: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: object) -> None:
        raise OSError("not permitted")

    monkeypatch.setattr(freshness.os, "nice", refuse)
    monkeypatch.setattr(freshness.os, "setpriority", refuse)
    freshness._lowest_priority()


def test_the_hook_file_is_the_one_tested() -> None:
    assert (HOOKS_DIR / "ccw-freshness-check.py").is_file()
