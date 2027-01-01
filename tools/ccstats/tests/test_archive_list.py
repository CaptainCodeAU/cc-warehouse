"""The counter reads the archive's nightly list instead of walking the archive (#11540).

Same sessions, same numbers; a list that cannot be trusted means a walk that says why,
and a file that cannot be counted is always named, never quietly missing.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import collect
import common
import pytest

from cc_warehouse import archive, session_list
from conftest import assistant, payload, user

A, B, C = (f"{digit * 8}-1111-4111-8111-{digit * 12}" for digit in "abc")


def talk(out: int, *more: int) -> bytes:
    return payload(
        user("2026-06-10T01:00:00.000Z"),
        *(assistant(f"2026-06-10T01:0{i}:05.000Z", out=n) for i, n in enumerate((out, *more))),
    )


class World:
    def __init__(self, tmp_path: Path, patch: pytest.MonkeyPatch) -> None:
        self.tmp, self.patch = tmp_path, patch
        self.root, self.live = tmp_path / "view", tmp_path / "live"
        self.out = tmp_path / "out"
        self.root.mkdir()
        (self.live / "demo").mkdir(parents=True)
        archive.init_root(self.root, "UTC")
        patch.setattr(collect, "ARCHIVE", self.root)
        patch.setattr(collect, "LIVE", self.live)
        self.only_sends(True)

    def only_sends(self, yes: bool, away: str | None = None) -> None:
        self.patch.setattr(collect, "SEND_ONLY", yes)
        self.patch.setattr(collect, "view_away", lambda: away)

    def put(self, uuid: str, data: bytes, label: str = "widget") -> Path:
        path = self.root / label / f"20260610-010000+0000_{uuid}" / f"{uuid}.jsonl"
        return self._write(path, data)

    def agent(self, parent: str, name: str, data: bytes) -> Path:
        folder = self.root / "widget" / f"20260610-010000+0000_{parent}"
        return self._write(folder / "subagents" / "2026-06-10" / f"{name}.jsonl", data)

    def here(self, uuid: str, data: bytes) -> Path:
        return self._write(self.live / "demo" / f"{uuid}.jsonl", data)

    def _write(self, path: Path, data: bytes) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        # The fraction a network drive cannot carry: it keeps steps of 100 ns.
        at = 1_750_000_000_123_456_789
        os.utime(path, ns=(at, at))
        return path

    def list(self, hours: float = 5) -> None:
        session_list.write(self.root, datetime.now(UTC) - timedelta(hours=hours))

    def run(self, *flags: str, code: int = 0) -> dict[str, object]:
        self.patch.setattr(
            sys, "argv", ["collect.py", "--out", str(self.out), "--quiet", *flags]
        )
        assert collect.main() == code
        return json.loads((self.out / "collect-report.json").read_text()) if not code else {}

    def rows(self) -> list[tuple[object, ...]]:
        conn = sqlite3.connect(self.out / "sessions.sqlite")
        conn.row_factory = None
        found = conn.execute("SELECT * FROM session ORDER BY key").fetchall()
        conn.close()
        return found

    def column(self, name: str) -> dict[str, object]:
        conn = sqlite3.connect(self.out / "sessions.sqlite")
        found = dict(conn.execute(f"SELECT key, {name} FROM session").fetchall())
        conn.close()
        return found

    def no_walking(self) -> None:
        def walked() -> list[collect.Source]:
            raise AssertionError("it walked the archive")

        self.patch.setattr(collect, "discover_archive", walked)


@pytest.fixture()
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    return World(tmp_path, monkeypatch)


def test_the_list_finds_what_the_walk_finds(world: World) -> None:
    world.put(A, talk(1))
    world.put(A, talk(1), label="Widget-two")
    world.put(B, talk(2), label="a b\té")
    world.agent(A, "agent-x1", talk(3))
    world.agent(A, "x2", talk(4))
    folder = world.root / "widget" / f"20260610-010000+0000_{A}"
    for rel in (".odd.jsonl", "two.jsonl", "subagents/top.jsonl", "subagents/a/b/c.jsonl",
                "subagents/a-b/c.jsonl", "model-calls/no.jsonl", "subagents/notes.txt"):
        world._write(folder / rel, talk(5))
    for rel in ("_not-sessions/j/k/l.jsonl", "locks/a/b.jsonl", "widget/loose.jsonl",
                "widget/no-stamp/x.jsonl", "loose.jsonl"):
        world._write(world.root / rel, talk(6))
    world.list()

    def plain(found: list[collect.Source]) -> list[tuple[object, ...]]:
        return [(s.path, s.tree, s.container, s.is_subagent, s.parent) for s in found]

    walked = collect.discover_archive()
    rows = session_list.read(world.root, datetime.now(UTC)).entries
    # The order too: between two copies of one size, the later one counts.
    assert plain(collect.from_list(rows)) == plain(walked)
    assert len(walked) > 8


def test_the_same_rows_with_the_list_and_without(world: World) -> None:
    world.put(A, talk(1))
    world.put(B, talk(2, 3))
    world.agent(A, "x1", talk(4))
    world.here(B, talk(2))
    world.here(C, talk(7))
    world.list()
    assert world.run("--no-list", "--no-cache")["archive_found_by"] == "walk"
    walked = world.rows()
    world.no_walking()
    report = world.run("--no-cache")
    assert report["archive_found_by"] == "list"
    assert report["list_made_from"] == str(world.root)
    assert world.rows() == walked and len(walked) == 4
    assert report["duplicate_payloads_collapsed"] == 1


def test_without_send_only_it_walks_and_says_nothing(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.only_sends(False)
    world.put(A, talk(1))
    session_list.write(world.root, datetime.now(UTC))
    world.put(B, talk(2))
    report = world.run()
    assert report["archive_found_by"] == "walk" and report["sessions_parsed"] == 2
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("state", ["none", "cut", "old", "other"])
def test_a_list_that_cannot_be_trusted_means_a_walk_that_says_why(
    world: World, capsys: pytest.CaptureFixture[str], state: str
) -> None:
    world.put(A, talk(1))
    place = world.root / session_list.FILE
    if state != "none":
        world.list(hours=40 if state == "old" else 5)
    if state == "cut":
        place.write_bytes(place.read_bytes()[:-9])
    if state == "other":
        row = json.loads(place.read_bytes())
        row["archive"]["created"] = "2001-01-01T00:00:00+00:00"
        place.write_text(json.dumps(row))
    world.put(B, talk(2))
    report = world.run()
    assert report["sessions_parsed"] == 2
    assert report["archive_found_by"] == "walk"
    why = str(report["list_not_used"])
    assert {"none": "no list", "cut": "cannot be read", "old": "40 h old",
            "other": "another archive"}[state] in why
    assert why in capsys.readouterr().out


def test_an_archive_that_is_away_stops_the_run_and_keeps_the_last_numbers(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.put(A, talk(1))
    world.list()
    world.run()
    before = world.rows()
    world.only_sends(True, away="the view is not mounted")
    world.run(code=1)
    assert "the view is not mounted" in capsys.readouterr().err
    assert world.rows() == before


# --- files that changed or went since the night ----------------------------------------


def test_a_session_that_grew_since_the_night_is_counted_whole(world: World) -> None:
    world.put(A, talk(1))
    world.list()
    world.here(A, talk(1, 50))
    world.run()
    assert world.column("tok_output") == {A: 51}


def test_an_archived_file_that_grew_is_read_with_its_real_size(world: World) -> None:
    world.put(A, talk(1))
    world.list()
    grown = world.put(A, talk(1, 50))
    world.run()
    assert world.column("tok_output") == {A: 51}
    # The cache holds the real size, so the next night's list finds the row.
    world.list()
    assert world.run()["cache_hits"] == 1
    assert grown.exists()


def test_a_listed_file_that_is_gone_is_counted_from_this_machines_copy(world: World) -> None:
    gone = world.put(A, talk(1, 2))
    world.list()
    gone.unlink()
    world.here(A, talk(1))
    report = world.run()
    assert world.column("source_tree") == {A: "live"}
    assert report["listed_files_gone"] == []


def test_a_listed_file_that_is_gone_everywhere_is_named(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    gone = world.put(A, talk(1))
    world.put(B, talk(2))
    world.list()
    gone.unlink()
    report = world.run()
    assert report["sessions_parsed"] == 1
    assert report["listed_files_gone"] == [str(gone)]
    assert "1 listed file" in capsys.readouterr().out


def test_an_archive_that_goes_away_half_way_stops_the_run(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.put(A, talk(1))
    world.list()
    world.run()
    before = world.rows()
    world.put(B, talk(2))
    world.list()
    real = collect.from_list

    def then_gone(rows: list[session_list.Entry]) -> list[collect.Source]:
        world.root.rename(world.tmp / "elsewhere")
        return real(rows)

    world.patch.setattr(collect, "from_list", then_gone)
    world.run(code=1)
    assert "the last numbers stay" in capsys.readouterr().err
    assert world.rows() == before


# --- the cache -------------------------------------------------------------------------


def test_a_network_drives_coarser_times_still_match(world: World) -> None:
    path = world.put(A, talk(1))
    os.utime(path, ns=(1_750_000_000_123_456_700,) * 2)  # as the drive shows it
    world.run("--no-list")
    os.utime(path, ns=(1_750_000_000_123_456_789,) * 2)  # as the server lists it
    world.list()
    assert world.run()["cache_hits"] == 1


@pytest.mark.parametrize("by", ["list", "walk"])
def test_the_cache_is_kept_over_a_change_of_root(world: World, by: str) -> None:
    world.put(A, talk(1))
    world.agent(A, "x1", talk(4))
    world.put(B, talk(2))
    world.only_sends(False)
    world.run()
    numbers = world.column("tok_output")
    new = world.tmp / "new-view"
    shutil.copytree(world.root, new)
    world.patch.setattr(collect, "ARCHIVE", new)
    world.root = new
    world.only_sends(True)
    world.put(B, talk(2, 3))  # the server's copy is another one: another size
    world.list()
    report = world.run(*(["--no-list"] if by == "walk" else []))
    assert (report["cache_hits"], report["cache_rescanned"]) == (2, 1)
    assert world.column("tok_output") == {**numbers, B: 5}
    assert all(str(p).startswith(f"{new}/") for p in world.column("source_path").values())
    assert world.run()["cache_hits"] == 3


@pytest.mark.parametrize("what", ["time", "place"])
def test_a_row_of_another_time_or_session_folder_is_not_taken(world: World, what: str) -> None:
    path = world.put(A, talk(1))
    world.run("--no-list")
    if what == "time":
        os.utime(path, ns=(1_750_000_001_000_000_000,) * 2)
    else:
        path.unlink()
        world.put(A, talk(1), label="my-widget")
    world.list()
    assert world.run()["cache_hits"] == 0


# --- a list named by hand --------------------------------------------------------------


def test_a_list_named_by_hand_is_used_without_send_only(world: World) -> None:
    world.only_sends(False)
    world.put(A, talk(1))
    world.list()
    mine = world.tmp / "mine.json"
    (world.root / session_list.FILE).rename(mine)
    world.no_walking()
    report = world.run("--list", str(mine))
    assert report["archive_found_by"] == "list" and report["sessions_parsed"] == 1


@pytest.mark.parametrize("flags", [["--list"], ["--list", "nowhere.json"],
                                   ["--list", "x.json", "--no-list"]])
def test_a_list_named_by_hand_that_cannot_be_used_stops_the_run(
    world: World, capsys: pytest.CaptureFixture[str], flags: list[str]
) -> None:
    world.put(A, talk(1))
    world.no_walking()
    world.run(*flags, code=2)
    assert capsys.readouterr().err.startswith("error: ")


# --- where the counter looks -----------------------------------------------------------


@pytest.mark.parametrize("only", [True, False])
def test_a_machine_that_only_sends_reads_the_servers_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, only: bool
) -> None:
    (tmp_path / "xdg/cc-warehouse").mkdir(parents=True)
    (tmp_path / "xdg/cc-warehouse/config.toml").write_text(
        f'send_only = {str(only).lower()}\narchive_root = "{tmp_path}/old"\n'
        '[send]\nto = "a@box.example"\nkey = "/keys/a"\n'
        f'[ask]\nto = "b@box.example"\nkey = "/keys/b"\nview = "{tmp_path}/view"\n'
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    _data, seen, old, sends = common._warehouse_paths()
    assert (seen, old, sends) == (
        tmp_path / ("view" if only else "old"), tmp_path / "old", only
    )
    assert (common.view_away() is None) is (not only)
