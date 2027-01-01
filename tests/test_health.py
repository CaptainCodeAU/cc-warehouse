"""Oracle tests: `ccw health` asks the server whether its archive is being kept, and a
server is judged by its own sweep, never by a capture hook (#11540, stage 3)."""

import json
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import ask_world
import pytest
from ask_world import World

from conftest import run_ccw


@pytest.fixture()
def world(
    ccw_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[World]:
    yield from ask_world.make(ccw_env, tmp_path, monkeypatch)


def swept(world: World, hours: float = 5, **more: object) -> None:
    at = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
    row = {"machine": "box", "at": at, "share": "written", "share_written_at": at,
           "items": 9, "stored": 2, "failed": 0, **more}
    world.open()
    (world.seen / "_heartbeat.json").write_text(json.dumps(row))
    world.shut()


def test_a_server_whose_sweep_ran_is_well(world: World) -> None:
    swept(world)
    asked = world.asks("health")
    assert asked.code == 0, asked.out + asked.err
    assert "hook" not in asked.out and "FAIL" not in asked.out
    assert asked.out.splitlines()[-1] == "health: the server's archive is being kept"
    assert [call[1] for call in world.calls()] == [["ask"]]


def test_it_is_the_same_typed_on_the_server(world: World) -> None:
    swept(world)
    own, asked = world.there("health"), world.asks("health")
    assert (asked.code, asked.out, asked.err) == (own.code, own.out, own.err)


@pytest.mark.parametrize("state", ["old", "none", "damaged", "future"])
def test_a_sweep_that_did_not_run_is_a_failure(world: World, state: str) -> None:
    swept(world, hours={"old": 37, "future": -30}.get(state, 5))
    if state in ("none", "damaged"):
        world.open()
        place = world.seen / "_heartbeat.json"
        place.unlink() if state == "none" else place.write_text("{")
        world.shut()
    asked = world.asks("health")
    assert asked.code == 1
    assert "FAIL sweep" in asked.out
    assert asked.out.splitlines()[-1] == "health: the server's archive is NOT being kept"


def test_failures_inside_a_sweep_are_said_and_do_not_fail_it(world: World) -> None:
    swept(world, failed=3, unfiled=4)
    asked = world.asks("health")
    assert asked.code == 0
    assert "3 failed" in asked.out and "4 " in asked.out


def test_an_archive_with_no_marker_is_a_failure(world: World) -> None:
    swept(world)
    world.open()
    (world.seen / "_archive-root.json").unlink()
    world.shut()
    asked = world.asks("health")
    assert asked.code == 1 and "FAIL archive root" in asked.out


def test_no_answer_is_not_a_bill_of_health(world: World) -> None:
    world.fault("away")
    asked = world.asks("health")
    assert (asked.code, asked.out) == (3, "")
    assert asked.err == "Error: the server did not answer\n"


def test_with_no_ask_table_it_judges_this_machines_own_archive(world: World) -> None:
    config = Path(world.mac["HOME"]) / ".config/cc-warehouse/config.toml"
    config.write_text("")
    done = run_ccw(["health"], world.mac)
    assert done.code == 1 and "FAIL archive root" in done.out
    assert world.calls() == []


def test_it_takes_no_words(world: World) -> None:
    assert world.asks("health", "--all").code == 2
