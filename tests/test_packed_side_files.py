"""Oracle tests: the side files of a packed session still reach the archive (#13002).

Packing takes only the transcript (`<id>.jsonl` becomes `<id>.jsonl.zst`). Its side
folder and its file-history stay where they are, and until 25 Dec 2026 no sweep looked
at them again.
"""

from pathlib import Path

import pytest
from test_project_memory_skip import ENCODED, UUID_A, configure, projects, put, session

from cc_warehouse import filed, sweep
from cc_warehouse.config import load_config
from conftest import run_cli, write_transcript

RESULT = f"{ENCODED}/{UUID_A}/tool-results/b1.txt"


@pytest.fixture
def folder(ccw_env: dict[str, str], tmp_path: Path) -> Path:
    """One archived session with one tool result, then packed."""
    root = tmp_path / "archive"
    configure(ccw_env, root, keep_objects=False)
    transcript = write_transcript(ccw_env, session(UUID_A), session_id=UUID_A)
    put(ccw_env, RESULT, b"first")
    assert run_cli(["sweep", "--quiet"]).code == 0
    transcript.rename(transcript.with_name(f"{UUID_A}.jsonl.zst"))
    (found,) = root.glob(f"*/*{UUID_A}")
    return found


def test_a_new_and_a_changed_side_file_are_both_kept(
    folder: Path, ccw_env: dict[str, str]
) -> None:
    put(ccw_env, RESULT, b"second")
    put(ccw_env, f"{ENCODED}/{UUID_A}/tool-results/b2.txt", b"late")
    history = projects(ccw_env).parent / "file-history" / UUID_A
    history.mkdir(parents=True)
    (history / "abc@v1").write_bytes(b"snapshot")
    assert run_cli(["sweep", "--quiet"]).code == 0
    assert {p.read_bytes() for p in (folder / "tool-results").iterdir()} == {
        b"first",
        b"second",
        b"late",
    }
    assert (folder / "file-history" / "abc@v1").read_bytes() == b"snapshot"
    assert run_cli(["archive", "--to", str(folder.parents[1]), "--verify"]).code == 0


def test_unchanged_side_files_are_not_read_back_every_night(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    day = [800_000]
    monkeypatch.setattr(filed, "today", lambda: day[0])
    visits: list[str] = []
    real = sweep._sidecars_of  # pyright: ignore[reportPrivateUsage]

    def counted(*args: object) -> object:
        visits.append("visit")
        return real(*args)  # type: ignore[arg-type]

    monkeypatch.setattr(sweep, "_sidecars_of", counted)
    assert run_cli(["sweep", "--quiet"]).code == 0
    assert run_cli(["sweep", "--quiet"]).code == 0
    assert len(visits) == 1, "the archive was read again though nothing changed"
    for _ in range(filed.EVERY_DAYS):
        day[0] += 1
        assert run_cli(["sweep", "--quiet"]).code == 0
    assert len(visits) >= 2, "a damaged copy would never be noticed"


def test_a_lost_archive_folder_is_not_taken_as_filed(
    folder: Path, tmp_path: Path, ccw_env: dict[str, str]
) -> None:
    assert run_cli(["sweep", "--quiet"]).code == 0
    folder.rename(tmp_path / "elsewhere")
    actions = {outcome.action for outcome in sweep.sweep(load_config()).outcomes}
    assert "skipped-sidecars-no-parent" in actions


def test_a_packed_session_the_catalog_never_held_is_left_alone(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    root = tmp_path / "archive"
    configure(ccw_env, root, keep_objects=False)
    put(ccw_env, f"{ENCODED}/{UUID_A}.jsonl.zst", b"packed")
    put(ccw_env, RESULT, b"x")
    assert run_cli(["sweep", "--quiet"]).code == 0
    assert not list(root.rglob("b1.txt"))
