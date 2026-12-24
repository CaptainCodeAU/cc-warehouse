"""Oracle tests: a write the drive damaged is never kept as the archive's copy (#13012).

THE INCIDENT, 25 Dec 2026: the sweep wrote a 225 MB session to the network drive;
write and fsync both reported success, and 117 blocks of the copy were zeros. The
size was right, so nothing noticed, and an equal-size offer was refused, so
nothing could have mended it.

`LossyDrive` stands in for that drive: fsync reports success and some of the bytes
just written are zeros.
"""

import errno
import json
import os
from pathlib import Path
from typing import cast

import pytest

from cc_warehouse import archive, notify, store
from cc_warehouse.render import RenderOptions
from conftest import (
    basic_session,
    claude_projects,
    entry,
    jsonl,
    mark_archive,
    run_cli,
    subagent_session,
    write_transcript,
)

UUID_A = "aaaaaaaa-1111-4111-8111-111111111111"
AT = 100
LOST = 64


class LossyDrive:
    """fsync that succeeds and zeroes LOST bytes at AT, for the first `times`
    files longer than that whose descriptor it is given."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, times: int) -> None:
        self.left = times
        self.hits = 0
        self.real = os.fsync
        monkeypatch.setattr(os, "fsync", self.fsync)

    def fsync(self, fd: int) -> None:
        if self.left and os.fstat(fd).st_size > AT + LOST:
            self.left -= 1
            self.hits += 1
            os.pwrite(fd, b"\0" * LOST, AT)
        self.real(fd)


def zeroed(data: bytes) -> bytes:
    return data[:AT] + b"\0" * LOST + data[AT + LOST :]


def session(text: str = "hello there") -> bytes:
    return basic_session(session_id=UUID_A) + jsonl(
        entry("user", text, "2026-01-01T10:09:00.000Z", session_id=UUID_A)
    )


def folder_of(root: Path) -> Path:
    return next(p for p in root.glob("*/*") if p.name.endswith(UUID_A))


@pytest.fixture(autouse=True)
def quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    def silent(*_args: object) -> None:
        return None

    monkeypatch.setattr(notify, "alert", silent)
    monkeypatch.setattr(notify, "speak", silent)
    store.take_write_faults()


@pytest.fixture()
def live(ccw_env: dict[str, str], tmp_path: Path) -> tuple[dict[str, str], Path]:
    root = mark_archive(tmp_path / "archive")
    config = Path(ccw_env["HOME"]) / ".config" / "cc-warehouse" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(f'archive_root = "{root}"\nkeep_objects = false\n', encoding="utf-8")
    return ccw_env, root


def log_of(env: dict[str, str]) -> list[dict[str, object]]:
    path = Path(env["CCW_ROOT"]) / "logs" / "capture.jsonl"
    return [cast(dict[str, object], json.loads(line)) for line in path.read_text().splitlines()]


def faults(env: dict[str, str]) -> list[str]:
    return [str(r["message"]) for r in log_of(env) if r["status"] == "write-fault"]


# ---------------------------------------------------------------------------
# The write itself
# ---------------------------------------------------------------------------


def test_a_damaged_write_is_written_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    drive = LossyDrive(monkeypatch, times=1)
    store.atomic_write(tmp_path / "a.jsonl", session(), check=True)
    assert drive.hits == 1, "the drive never misbehaved, so this proves nothing"
    assert (tmp_path / "a.jsonl").read_bytes() == session()
    ((_at, message),) = store.take_write_faults()
    assert f"{0}-" in message and "a.jsonl" in message and "try 1 of 3" in message


def test_a_drive_that_never_keeps_the_bytes_raises_and_the_old_copy_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "a.jsonl"
    target.write_bytes(b"the old copy\n")
    LossyDrive(monkeypatch, times=99)
    with pytest.raises(OSError) as caught:
        store.atomic_write(target, session(), check=True)
    assert caught.value.errno == errno.EIO
    assert target.read_bytes() == b"the old copy\n"
    strays = [p for p in tmp_path.iterdir() if p != target]
    assert all(store.is_temp_name(p.name) and p.stat().st_size == 0 for p in strays), strays
    assert len(store.take_write_faults()) == 3


def test_the_fault_names_the_lost_range_and_that_it_is_zeros(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whoever looks at the drive needs the minute and the place."""
    block = 16 * 1024
    data = b"x" * (3 * block)
    real = os.fsync
    done: list[int] = []

    def lose_the_middle_block(fd: int) -> None:
        if not done:
            done.append(fd)
            os.pwrite(fd, b"\0" * block, block)
        real(fd)

    monkeypatch.setattr(os, "fsync", lose_the_middle_block)
    store.atomic_write(tmp_path / "a", data, check=True)
    ((at, message),) = store.take_write_faults()
    assert "zeros in 1 range(s): 16384-32768" in message
    assert at.startswith("20") and "T" in at


def test_a_write_larger_than_one_piece_arrives_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store, "WRITE_PIECE_BYTES", 1000)
    data = os.urandom(12_345)
    store.atomic_write(tmp_path / "a", data, check=True)
    assert (tmp_path / "a").read_bytes() == data
    assert store.take_write_faults() == []


@pytest.mark.parametrize(
    ("held", "offered", "expected"),
    [
        (b"ab\0\0ef", b"abcdef", True),
        (b"abcdef", b"abcdef", False),
        (b"ab\0\0eX", b"abcdef", False),
        (b"ab\0\0e", b"abcdef", False),
        (b"abcdef", b"ab\0\0ef", False),
    ],
)
def test_only_zeroed_means_nothing_but_zeros_differ(
    held: bytes, offered: bytes, expected: bool
) -> None:
    assert store.only_zeroed(held, offered) is expected


# ---------------------------------------------------------------------------
# Every writer of source bytes checks; each heals a zeroed copy
# ---------------------------------------------------------------------------


def write_source(root: Path, data: bytes) -> Path:
    return archive.write_source(root, "widget", data, "UTC", fallback_stem="session")


def write_folder(root: Path, data: bytes) -> Path:
    return archive.write_session_folder(
        root, "widget", data, RenderOptions(), "UTC", fallback_stem="session"
    ).jsonl


def write_agent(root: Path, data: bytes) -> Path:
    return archive.write_subagent(root, "widget", data, "UTC").jsonl


WRITERS = {
    "write_source": (write_source, session()),
    "write_session_folder": (write_folder, session()),
    "write_subagent": (write_agent, subagent_session()),
}


@pytest.mark.parametrize("name", sorted(WRITERS))
def test_every_transcript_writer_survives_one_damaged_write(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write, data = WRITERS[name]
    drive = LossyDrive(monkeypatch, times=1)
    assert write(tmp_path, data).read_bytes() == data
    assert drive.hits == 1


@pytest.mark.parametrize("name", sorted(WRITERS))
def test_every_transcript_writer_heals_a_copy_with_zeroed_blocks(name: str, tmp_path: Path) -> None:
    write, data = WRITERS[name]
    path = write(tmp_path, data)
    path.write_bytes(zeroed(data))
    assert write(tmp_path, data).read_bytes() == data
    assert ["healed" in message for _at, message in store.take_write_faults()] == [True]


@pytest.mark.parametrize("name", sorted(WRITERS))
def test_any_other_same_size_difference_is_still_refused(name: str, tmp_path: Path) -> None:
    write, data = WRITERS[name]
    path = write(tmp_path, data)
    other = zeroed(data)[:-2] + b"X\n"
    path.write_bytes(other)
    write(tmp_path, data)
    assert path.read_bytes() == other
    assert store.take_write_faults() == []


def test_a_side_file_survives_one_damaged_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    data = b"a tool result " * 40
    (source / "one.txt").write_bytes(data)
    folder = tmp_path / "folder"
    folder.mkdir()
    drive = LossyDrive(monkeypatch, times=1)
    copied = archive.copy_companion_dir(folder, "tool-results", source)
    assert (drive.hits, copied.written) == (1, 1)
    assert (folder / "tool-results" / "one.txt").read_bytes() == data


# ---------------------------------------------------------------------------
# Through the commands
# ---------------------------------------------------------------------------


def test_a_sweep_logs_the_fault_and_keeps_a_whole_copy(
    live: tuple[dict[str, str], Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    env, root = live
    write_transcript(env, session(), session_id=UUID_A)
    drive = LossyDrive(monkeypatch, times=1)
    assert run_cli(["sweep", "--quiet"]).code == 0
    assert drive.hits == 1
    assert (folder_of(root) / f"{UUID_A}.jsonl").read_bytes() == session()
    (message,) = faults(env)
    assert "try 1 of 3" in message


def damaged_archive(env: dict[str, str], root: Path) -> Path:
    """One captured, ended session whose archived transcript lost a block."""
    write_transcript(env, session(), session_id=UUID_A)
    assert run_cli(["sweep", "--quiet"]).code == 0
    copy = folder_of(root) / f"{UUID_A}.jsonl"
    copy.write_bytes(zeroed(session()))
    return copy


def test_repair_puts_a_damaged_transcript_back_from_its_source(
    live: tuple[dict[str, str], Path],
) -> None:
    env, root = live
    copy = damaged_archive(env, root)
    assert run_cli(["repair"]).code == 0
    assert copy.read_bytes() == session()
    assert any(message.startswith("healed: ") for message in faults(env))
    assert any("restored from ~/.claude" in str(r.get("message")) for r in log_of(env))
    assert archive.verify_folder(copy.parent, "UTC") == []


def test_repair_draws_the_pages_a_damaged_transcript_never_got(
    live: tuple[dict[str, str], Path],
) -> None:
    """The incident's own shape: the copy was damaged before its first render."""
    env, root = live
    copy = damaged_archive(env, root)
    for name in ("manifest.json", "transcript.md"):
        (copy.parent / name).rename(root.parent / name)
    assert run_cli(["repair"]).code == 0
    assert copy.read_bytes() == session()
    assert archive.verify_folder(copy.parent, "UTC") == []


@pytest.mark.parametrize("change", ["source grew", "source gone", "not only zeros"])
def test_repair_leaves_a_damaged_transcript_it_cannot_prove(
    change: str, live: tuple[dict[str, str], Path]
) -> None:
    env, root = live
    copy = damaged_archive(env, root)
    source = next(claude_projects(env).glob(f"*/{UUID_A}.jsonl"))
    if change == "source grew":
        source.write_bytes(session("hello there, and more"))
    elif change == "source gone":
        source.rename(root.parent / "elsewhere.jsonl")
    else:
        copy.write_bytes(copy.read_bytes()[:-2] + b"X\n")
    damaged = copy.read_bytes()
    run_cli(["repair", "--quiet"])
    assert copy.read_bytes() == damaged


def test_a_build_that_meets_a_damaged_transcript_hands_it_to_repair(
    live: tuple[dict[str, str], Path],
) -> None:
    """Repair checks its 25 newest folders and every held one, so a build that
    cannot draw an older damaged session must hold it, or nothing mends it."""
    env, root = live
    copy = damaged_archive(env, root)
    assert run_cli(["build", "--rebuild"]).code == 1
    held = [r for r in log_of(env) if r["status"] == archive.WRITER_HELD]
    assert [r["session_uuid"] for r in held] == [UUID_A]
    assert "archived copy differs" in str(held[0]["message"])
    assert run_cli(["repair", "--quiet"]).code == 0
    assert copy.read_bytes() == session()
