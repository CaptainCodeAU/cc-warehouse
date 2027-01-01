"""Oracle tests: `ccw list` writes one list of the archive's session files, for the
statistics page, and never a short or a doubtful one (#11540, stage 3)."""

import json
import os
import re
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import send_only_world

from cc_warehouse import archive, compare, session_list, store
from conftest import mark_archive, run_cli

AT = 1_700_000_000_123_456_789
NOW = datetime(2026, 5, 2, 3, 0, tzinfo=UTC)
SESSION = "widget/20260105-100000+0000_aaaa/aaaa.jsonl"
AGENT = "widget/20260105-100000+0000_aaaa/subagents/2026-01-05/b1.jsonl"


def put(root: Path, rel: str, data: bytes = b"{}\n", at_ns: int = AT) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, ns=(at_ns, at_ns))


@pytest.fixture()
def root(ccw_env: dict[str, str], tmp_path: Path) -> Path:
    place = mark_archive(tmp_path / "archive")
    config = Path(ccw_env["HOME"]) / ".config/cc-warehouse/config.toml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(f'archive_root = "{place}"\narchive_timezone = "UTC"\n')
    put(place, SESSION, b"12345\n")
    put(place, AGENT, b"123\n")
    return place


def tree(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()
    }


def listed(root: Path) -> list[object]:
    return json.loads((root / session_list.FILE).read_bytes())["files"]


def test_it_writes_each_session_file_with_its_size_and_time(root: Path) -> None:
    done = run_cli(["list"])
    assert (done.code, done.err) == (0, "")
    assert re.fullmatch(r"list: 2 files in \S+\n", done.out)
    assert listed(root) == [
        [SESSION, 6, 1_700_000_000_123_456_789],
        [AGENT, 4, 1_700_000_000_123_456_789],
    ]


def test_it_writes_nothing_else(root: Path, ccw_env: dict[str, str]) -> None:
    before = tree(root)
    home = sorted(Path(ccw_env["CCW_ROOT"]).rglob("*"))
    assert run_cli(["list"]).code == 0
    after = tree(root)
    del after[session_list.FILE]
    assert after == before
    assert sorted(Path(ccw_env["CCW_ROOT"]).rglob("*")) == home


def test_what_is_not_a_session_file_is_left_out(root: Path) -> None:
    for rel in (
        "_not-sessions/journals/x/y.jsonl",
        "_orphaned-subagents/p/q/r.jsonl",
        "locks/a/b.jsonl",
        "widget/loose.jsonl",
        "widget/20260105-100000+0000_aaaa/transcript.md",
        "widget/20260105-100000+0000_aaaa/model-calls/calls.jsonl",
        "widget/20260105-100000+0000_aaaa/subagents/2026-01-05/b1.meta.json",
        "loose.jsonl",
    ):
        put(root, rel)
    assert run_cli(["list"]).code == 0
    assert [row[0] for row in json.loads((root / session_list.FILE).read_bytes())["files"]] == [
        SESSION,
        AGENT,
    ]


def test_it_has_the_heartbeats_file_rights(root: Path) -> None:
    store.atomic_write(root / archive.HEARTBEAT_REMOTE, b"{}\n")
    assert run_cli(["list"]).code == 0
    mode = stat.S_IMODE((root / session_list.FILE).stat().st_mode)
    assert mode == stat.S_IMODE((root / archive.HEARTBEAT_REMOTE).stat().st_mode)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can list every folder")
def test_a_folder_it_cannot_list_means_no_new_list(root: Path) -> None:
    assert run_cli(["list"]).code == 0
    before = (root / session_list.FILE).read_bytes()
    put(root, "widget/20260106-100000+0000_cccc/cccc.jsonl")
    shut = root / "widget/20260105-100000+0000_aaaa/subagents"
    shut.chmod(0)
    try:
        done = run_cli(["list"])
    finally:
        shut.chmod(0o755)
    assert (done.code, done.out) == (1, "")
    assert "subagents" in done.err and "the last list stays" in done.err
    assert (root / session_list.FILE).read_bytes() == before


def test_a_list_that_cannot_be_written_is_one_line_and_exit_1(root: Path) -> None:
    (root / session_list.FILE).mkdir()
    done = run_cli(["list"])
    assert (done.code, done.out) == (1, "")
    assert len(done.err.splitlines()) == 1


@pytest.mark.parametrize("state", ["no marker", "no folder", "no setting"])
def test_without_a_proven_archive_it_refuses(
    root: Path, ccw_env: dict[str, str], state: str
) -> None:
    if state == "no setting":
        (Path(ccw_env["HOME"]) / ".config/cc-warehouse/config.toml").write_text("")
    elif state == "no marker":
        (root / archive.ROOT_MARKER).unlink()
    else:
        root.rename(root.with_name("elsewhere"))
    done = run_cli(["list"])
    assert (done.code, done.out) == (2, "")
    assert done.err.startswith("Error: ")
    assert state == "no folder" or not (root / session_list.FILE).exists()
    assert state != "no folder" or not root.exists()


def test_a_machine_that_only_sends_skips_it(
    ccw_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = send_only_world.make(ccw_env, tmp_path, monkeypatch)
    before = world.files()
    done = run_cli(["list"])
    assert (done.code, done.err) == (0, "")
    assert done.out.startswith("list: skipped: this machine only sends")
    assert world.files() == before


def test_the_nightly_compare_knows_the_file() -> None:
    assert session_list.FILE in compare._NOTE_FILES  # pyright: ignore[reportPrivateUsage]


# --- reading it ------------------------------------------------------------------------


def test_what_was_written_is_read_back(root: Path) -> None:
    assert session_list.write(root, NOW) == 2
    found = session_list.read(root, NOW + timedelta(hours=35))
    assert (found.at, found.root) == (NOW, str(root))
    rows = found.entries
    assert [(row.path, row.size) for row in rows] == [(SESSION, 6), (AGENT, 4)]
    assert rows[0].mtime_ns == 1_700_000_000_123_456_789


def refuses(root: Path, says: str, now: datetime = NOW) -> None:
    with pytest.raises(session_list.Unusable, match=says):
        session_list.read(root, now)


def test_no_list(root: Path) -> None:
    refuses(root, "no list")


def test_a_list_cut_short_anywhere(root: Path) -> None:
    session_list.write(root, NOW)
    whole = (root / session_list.FILE).read_bytes().rstrip()
    for end in range(0, len(whole), 7):
        (root / session_list.FILE).write_bytes(whole[:end])
        refuses(root, "cannot be read")


@pytest.mark.parametrize(("hours", "says"), [(37, "37 h old"), (-2, "in the future")])
def test_a_list_of_another_time(root: Path, hours: int, says: str) -> None:
    session_list.write(root, NOW)
    refuses(root, says, NOW + timedelta(hours=hours))


def test_a_list_of_another_archive(root: Path, tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    marker = json.loads((root / archive.ROOT_MARKER).read_bytes())
    marker["created"] = "2001-01-01T00:00:00+00:00"
    (other / archive.ROOT_MARKER).write_text(json.dumps(marker))
    session_list.write(root, NOW)
    (other / session_list.FILE).write_bytes((root / session_list.FILE).read_bytes())
    refuses(other, "another archive")


@pytest.mark.parametrize(
    "change",
    [
        {"form": 2},
        {"form": None},
        {"root": None},
        {"at": "yesterday"},
        {"at": "2026-05-02T03:00:00"},
        {"files": None},
        {"files": [["../../x/y.jsonl", 1, 1]]},
        {"files": [["/a/b/c.jsonl", 1, 1]]},
        {"files": [["a/b.jsonl", 1, 1]]},
        {"files": [["a/b/c.jsonl", "1", 1]]},
        {"files": [["a/b/c.jsonl", 1]]},
        {"files": [["a/b/c.jsonl", -1, 1]]},
    ],
)
def test_a_list_of_another_form(root: Path, change: dict[str, object]) -> None:
    session_list.write(root, NOW)
    row = json.loads((root / session_list.FILE).read_bytes())
    (root / session_list.FILE).write_text(json.dumps({**row, **change}))
    refuses(root, "form")


def test_an_empty_archive_has_an_empty_list(tmp_path: Path) -> None:
    empty = mark_archive(tmp_path / "empty")
    assert session_list.write(empty, NOW) == 0
    assert session_list.read(empty, NOW).entries == []
