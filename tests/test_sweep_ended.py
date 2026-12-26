"""`ccw sweep --ended`: a session whose tab was closed is saved, pages and all, the same
day, without the nightly sweep's cost (#12822)."""

import os
import time
from pathlib import Path

import pytest
from test_sweep_root_pause import UUID_A, UUID_B, UUID_C, Share, cataloged, configure, log_records

from cc_warehouse import archive, ended
from conftest import basic_session, lock_held_elsewhere, run_cli, warehouse_root, write_transcript

HOUR = 3600


@pytest.fixture
def root(ccw_env: dict[str, str], tmp_path: Path) -> Path:
    return configure(ccw_env, tmp_path)


def _left(env: dict[str, str], uuid: str, idle: float, more: str = "") -> Path:
    data = basic_session(session_id=uuid) + (more.encode() + b"\n" if more else b"")
    path = write_transcript(env, data, session_id=uuid)
    then = time.time() - idle
    os.utime(path, (then, then))
    return path


def test_only_idle_recent_sessions_are_saved_with_their_pages(
    ccw_env: dict[str, str], root: Path
) -> None:
    _left(ccw_env, UUID_A, HOUR)
    _left(ccw_env, UUID_B, 60)  # still being written
    _left(ccw_env, UUID_C, 9 * 24 * HOUR)  # the nightly sweep's
    result = run_cli(["sweep", "--ended", "--quiet"])
    assert result.code == 0, result.err
    assert "ended: 1 saved, 0 failed" in result.out
    assert cataloged(ccw_env) == {UUID_A}
    folder = next(p.parent for p in root.rglob(f"{UUID_A}.jsonl"))
    assert archive.verify_folder(folder, "UTC") == []


def test_a_second_run_saves_nothing_and_a_resumed_session_is_saved_again(
    ccw_env: dict[str, str], root: Path
) -> None:
    _left(ccw_env, UUID_A, HOUR)
    assert run_cli(["sweep", "--ended"]).code == 0
    before = len(log_records(ccw_env))
    assert "ended: 0 saved" in run_cli(["sweep", "--ended"]).out
    assert len(log_records(ccw_env)) == before  # a quiet hour leaves no line behind
    grown = _left(ccw_env, UUID_A, HOUR, '{"type":"queue-operation"}')
    assert "ended: 1 saved" in run_cli(["sweep", "--ended"]).out
    assert next(root.rglob(f"{UUID_A}.jsonl")).read_bytes() == grown.read_bytes()


def test_the_rehearsal_writes_nothing(ccw_env: dict[str, str], root: Path) -> None:
    path = _left(ccw_env, UUID_A, HOUR)
    result = run_cli(["sweep", "--ended", "--dry-run"])
    assert result.code == 0 and f"would-store: {path}" in result.out
    assert not (warehouse_root(ccw_env) / "catalog.sqlite").exists()
    assert not list(root.rglob(f"{UUID_A}.jsonl"))


def test_it_gives_way_to_a_running_sweep(ccw_env: dict[str, str], root: Path) -> None:
    _left(ccw_env, UUID_A, HOUR)
    with lock_held_elsewhere(warehouse_root(ccw_env), "sweep"):
        result = run_cli(["sweep", "--ended"])
    assert result.code == 0 and "skipped: a sweep is running" in result.out
    assert not (warehouse_root(ccw_env) / "catalog.sqlite").exists()


def test_the_drive_away_is_refused_and_nothing_is_made(
    ccw_env: dict[str, str], root: Path
) -> None:
    _left(ccw_env, UUID_A, HOUR)
    Share(root).drop()
    result = run_cli(["sweep", "--ended"])
    assert result.code == 1 and "ended: refused:" in result.err
    assert not root.exists()


def test_one_failure_is_named_and_the_rest_are_saved(
    ccw_env: dict[str, str], root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cc_warehouse import capture

    _left(ccw_env, UUID_A, HOUR)
    _left(ccw_env, UUID_B, 2 * HOUR)
    real = capture.capture_transcript

    def wrapped(config: object, path: Path, **kwargs: object) -> object:
        if path.stem == UUID_A:
            raise ValueError("a bug")
        return real(config, path, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(capture, "capture_transcript", wrapped)
    result = run_cli(["sweep", "--ended"])
    assert result.code == 1
    assert f"ended: failed: {UUID_A}.jsonl: ValueError: a bug" in result.err
    assert cataloged(ccw_env) == {UUID_B}


def test_another_option_beside_it_is_refused(ccw_env: dict[str, str], root: Path) -> None:
    assert run_cli(["sweep", "--ended", "--limit", "3"]).code == 1


def test_a_missing_source_is_no_error(ccw_env: dict[str, str], root: Path, tmp_path: Path) -> None:
    from cc_warehouse.config import load_config

    assert ended.waiting(load_config(), [tmp_path / "none"]) == []
