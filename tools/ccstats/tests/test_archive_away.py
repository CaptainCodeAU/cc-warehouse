"""The archive is on a network drive, and a day when that drive is away must not publish
a history of ~/.claude alone as if it were the whole (#13903): the run stops, and the
last good numbers stay as they were."""

from __future__ import annotations

import sys
from pathlib import Path

import collect
import pytest

from conftest import assistant, payload, user

SESSION = payload(
    user("2026-06-10T01:00:00.000Z"),
    assistant("2026-06-10T01:00:05.000Z", out=100),
)


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """One session in ~/.claude, one only in the archive. (archive, out)"""
    live = tmp_path / "live" / "demo"
    live.mkdir(parents=True)
    (live / "live-1.jsonl").write_bytes(SESSION)
    folder = tmp_path / "drive" / "archive" / "demo" / "20260610-010000_old-1"
    folder.mkdir(parents=True)
    (folder / "old-1.jsonl").write_bytes(SESSION)
    monkeypatch.setattr(collect, "ARCHIVE", tmp_path / "drive" / "archive")
    monkeypatch.setattr(collect, "LIVE", tmp_path / "live")
    out = tmp_path / "out"
    monkeypatch.setattr(sys, "argv", ["collect.py", "--out", str(out), "--quiet"])
    return tmp_path / "drive" / "archive", out


def _files(out: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in out.iterdir() if p.is_file()}


def test_with_the_archive_there_both_sessions_are_counted(world: tuple[Path, Path]) -> None:
    _archive, out = world
    assert collect.main() == 0
    assert '"sessions_parsed": 2' in (out / "collect-report.json").read_text()


def test_an_archive_that_is_away_stops_the_run_and_keeps_the_last_numbers(
    world: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    archive, out = world
    assert collect.main() == 0
    before = _files(out)
    archive.parent.rename(archive.parent.with_name("drive-away"))
    assert collect.main() != 0
    assert "is not there" in capsys.readouterr().err
    assert _files(out) == before


def test_an_archive_that_goes_away_half_way_stops_the_run_too(
    world: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    archive, out = world
    assert collect.main() == 0
    before = _files(out)
    real = collect.discover_live

    def leaves_meanwhile() -> list[collect.Source]:
        archive.parent.rename(archive.parent.with_name("drive-away"))
        return real()

    monkeypatch.setattr(collect, "discover_live", leaves_meanwhile)
    assert collect.main() != 0
    assert _files(out) == before
