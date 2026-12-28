"""Oracle tests: the server's intake stays inside its memory, and takes no more than any
machine sends (#11540, stage 2; the security round's point 5)."""

import shutil
import subprocess
import tracemalloc
from pathlib import Path

import pytest
from test_checked_writes import LossyDrive
from test_compare_kinds import BASE, MAIN, PROJECT, Pair
from test_compare_kinds import pair as pair  # the fixture
from test_intake_batch import bad_batch, state
from test_send_batch import SESSION, World, line, owner
from test_send_batch import world as world  # the fixture

from cc_warehouse import cli, compare, intake, send, store
from cc_warehouse.owner_lines import LineFile, has_every_line, lacks_only_owner_lines

A, B, C = line("a"), line("b"), line("c")
COPIES = [
    b"", b"\n", A, A + B, A + B + C, B + A, A + A, A + b"\n" + B, A + B[:30], B[:30],
    owner() + A, owner() + A + owner() + B, A + owner(), A + owner()[:-1], A[:-1],
]  # fmt: skip


@pytest.mark.parametrize("part", COPIES)
@pytest.mark.parametrize("whole", COPIES)
def test_a_file_gets_the_answer_its_bytes_get(tmp_path: Path, whole: bytes, part: bytes) -> None:
    (tmp_path / "whole").write_bytes(whole + b"never asked for")
    (tmp_path / "part").write_bytes(part + b"never asked for")
    one = LineFile(tmp_path / "whole", len(whole))
    two = LineFile(tmp_path / "part", len(part))
    assert has_every_line(one, two) == has_every_line(whole, part)
    assert lacks_only_owner_lines(two, one) == lacks_only_owner_lines(part, whole)


@pytest.mark.parametrize("change", ["grown", "trimmed", "clash"])
def test_a_long_session_is_never_held_whole(world: World, change: str) -> None:
    many = b"".join(line(f"{n} " + "x" * 20_000) for n in range(1_000))
    first, second = {
        "grown": (many, many + A),
        "trimmed": (owner() + many, many),
        "clash": (many + A, many + B),
    }[change]
    world.write(SESSION, first)
    world.round()
    world.write(SESSION, second)
    world.send()
    tracemalloc.start()
    try:
        receipt = intake.take(world.place)[-1]
        _now, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert receipt.ok
    assert state(receipt) == {
        "grown": None, "trimmed": intake.TRIMMED, "clash": intake.CLASH,
    }[change]  # fmt: skip
    assert peak < len(many) / 4, f"peak {peak:,} for {len(many):,} bytes"


def grown_on_its_way(world: World) -> bytes:
    """A long session in a batch, longer there than its list says. What was listed."""
    many = b"".join(line(f"{n} " + "x" * 20_000) for n in range(1_000))
    world.write(SESSION, many)
    world.send()
    with world.batch_file(SESSION).open("ab") as handle:
        handle.write(A)
    return many


def test_a_session_that_grew_on_its_way_is_never_held_whole(world: World) -> None:
    """#13645: 612 MB of memory for a 310 MB session, on the server."""
    many = grown_on_its_way(world)
    tracemalloc.start()
    try:
        receipt = intake.take(world.place)[-1]
        _now, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert receipt.ok
    assert world.kept(SESSION) == many
    assert peak < len(many) / 4, f"peak {peak:,} for {len(many):,} bytes"


@pytest.mark.parametrize("times", [1, 99])
def test_a_copy_the_drive_damages_is_never_kept(
    world: World, monkeypatch: pytest.MonkeyPatch, times: int
) -> None:
    """Damaged once, it is copied again; damaged every time, the file is not held."""
    many = grown_on_its_way(world)
    drive = LossyDrive(monkeypatch, times)
    store.take_write_faults()
    receipt = intake.take(world.place)[-1]
    assert drive.hits
    assert store.take_write_faults()
    if times == 1:
        assert receipt.ok
        assert world.kept(SESSION) == many
    else:
        assert (SESSION, intake.ERROR) in [
            (row.path.removeprefix(".claude/"), row.state) for row in receipt.files
        ]
        assert not (world.place / "keep/.claude" / SESSION).exists()


def test_a_file_over_the_limit_is_refused_and_the_rest_go_on(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(intake, "MAX_FILE_BYTES", 100)
    small, big = ".claude/projects/p/small.txt", ".claude/projects/p/big.txt"
    bad_batch(world, [(small, b"x" * 100), (big, b"x" * 101)])
    (receipt,) = intake.take(world.place)
    assert not receipt.ok
    assert [(row.path, row.state) for row in receipt.files] == [(big, intake.REFUSED)]
    assert (world.place / "keep" / small).is_file()


def test_a_list_with_too_many_files_is_not_used(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(send, "MAX_BATCH_FILES", 2)
    bad_batch(world, [(f".claude/projects/p/{n}.txt", b"x") for n in range(3)])
    (receipt,) = intake.take(world.place)
    assert "more than 2 files" in receipt.error
    assert not (world.place / "keep").exists()


@pytest.mark.parametrize("limit", ["MAX_BATCH_FILES", "MAX_BATCH_BYTES"])
def test_a_batch_that_holds_too_much_on_the_disk_is_set_aside_whole(
    world: World, monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    """Whatever its list says: the rest is not on it."""
    monkeypatch.setattr(send, limit, 3)
    monkeypatch.setattr(intake, "MAX_LIST_BYTES", 10_000)
    folder = bad_batch(world, [(".claude/projects/p/1.txt", b"x")])
    for n in range(4):
        (folder / f"files/.claude/projects/p/more-{n}").write_bytes(b"y" * 3_000)
    (receipt,) = intake.take(world.place)
    assert not receipt.ok
    assert "it holds more than 3" in receipt.error
    assert not (world.place / "keep").exists()
    assert (world.place / "done" / folder.name / "files/.claude/projects/p/1.txt").is_file()


def test_a_list_that_is_too_long_is_not_read(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(intake, "MAX_LIST_BYTES", 10)
    bad_batch(world, [(".claude/projects/p/1.txt", b"x")])
    (receipt,) = intake.take(world.place)
    assert receipt.error
    assert not (world.place / "keep").exists()


@pytest.mark.parametrize("claims", ["nothing", "too little", "the truth"])
def test_a_packed_file_that_unpacks_to_too_much_is_named_and_the_night_goes_on(
    pair: Pair, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, claims: str
) -> None:
    """Whatever its header says of its size: a forger writes that too."""
    if shutil.which("zstd") is None:
        pytest.skip("no zstd here")
    zeros, limit = bytes(50_000_000), 1_000_000
    packed = squeezed(zeros)
    if claims == "nothing":
        packed = squeezed(zeros, "--no-content-size")
        assert packed != squeezed(zeros)
    if claims == "too little":
        size = len(zeros).to_bytes(4, "little")
        assert packed.count(size, 0, 12) == 1
        packed = packed.replace(size, (1_000).to_bytes(4, "little"), 1)
    bomb = tmp_path / "bomb.zst"
    bomb.write_bytes(packed)
    monkeypatch.setattr(cli, "_UNPACKED_MOST", limit)
    unpack = cli._unzstd  # pyright: ignore[reportPrivateUsage]
    tracemalloc.start()
    try:
        with pytest.raises((ValueError, subprocess.CalledProcessError)):
            unpack(bomb)
        _now, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 3 * limit, f"peak {peak:,}"
    # A good one after it, by name, is still read and still found to be harmless.
    pair.send(
        {
            f"{PROJECT}/{MAIN}": BASE,
            f"{PROJECT}/{MAIN}.zst": squeezed(BASE),
            f"{PROJECT}/0-bomb.jsonl": BASE,
            f"{PROJECT}/0-bomb.jsonl.zst": packed,
        }
    )
    night = pair.night(unpack=unpack)
    assert not night.clean
    assert [
        (one.name, one.why) for one in night.unexplained if one.why == compare.PACKED_UNREAD
    ] == [(f"keep/.claude/{PROJECT}/0-bomb.jsonl.zst", compare.PACKED_UNREAD)]
    assert night.counts[compare.TWIN] == 1


def squeezed(data: bytes, *flags: str) -> bytes:
    size = [] if flags else [f"--stream-size={len(data)}"]
    call = ["zstd", "-qc", *flags, *size]
    return subprocess.run(call, input=data, capture_output=True, check=True).stdout
