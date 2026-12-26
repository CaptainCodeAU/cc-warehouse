"""Oracle tests: what the server does with a batch (#11540, stage 2): it trusts
nothing it was sent, keeps every line it is given, and says what it holds."""

import json
import os
import re
from collections.abc import Callable
from pathlib import Path

import pytest
from test_project_memory_skip import configure
from test_send_batch import (
    GOOD,
    PROJECT,
    SESSION,
    UUID_A,
    Row,
    World,
    files_under,
    line,
    owner,
)
from test_send_batch import world as world  # the fixture

from cc_warehouse import intake, send, store
from conftest import basic_session, run_cli

MEMORY = f"{PROJECT}/memory/MEMORY.md"


def state(receipt: intake.Receipt, rel: str = SESSION) -> str | None:
    found = [row.state for row in receipt.files if row.path == f".claude/{rel}"]
    return found[0] if found else None


def beside(world: World, folder: str, rel: str) -> list[bytes]:
    return sorted(files_under(world.place / folder / ".claude" / rel).values())


# --- a batch that is not right ---------------------------------------------------------


def test_a_batch_with_no_list_is_not_used(world: World) -> None:
    world.send()
    (path,) = (world.place / "drop").glob("batch-*/list.json")
    path.rename(world.place / "held-back")
    assert intake.take(world.place) == ()
    assert not (world.place / "keep").exists()


def test_a_dead_batch_is_set_aside_once_a_later_one_is_complete(world: World) -> None:
    world.send()
    (path,) = (world.place / "drop").glob("batch-*/list.json")
    path.rename(world.place / "held-back")
    (world.note / send.NOTE_FILE).write_bytes(b"")
    assert world.round().ok
    assert list((world.place / "drop").iterdir()) == []
    assert world.keep_tree() == GOOD


def test_a_batch_the_gate_has_shut_waits_even_behind_a_later_one(world: World) -> None:
    world.send()
    (shut,) = (world.place / "drop").iterdir()
    shut.chmod(0)
    try:
        assert intake.take(world.place) == ()
        (world.note / send.NOTE_FILE).write_bytes(b"")
        world.send()
        assert len(intake.take(world.place)) == 1  # the later one is taken
        assert list((world.place / "drop").iterdir()) == [shut]  # never set aside as cut
    finally:
        shut.chmod(0o700)
    assert [receipt.ok for receipt in intake.take(world.place)] == [True]


def test_a_damaged_file_is_named_and_sent_again(world: World) -> None:
    world.send()
    world.batch_file(SESSION).write_bytes(b"x" * len(GOOD[SESSION]))
    receipt = intake.take(world.place)[-1]
    assert not receipt.ok
    assert receipt.held == len(GOOD) - 1
    assert state(receipt) == intake.DAMAGED
    assert SESSION not in world.keep_tree()
    assert world.send().copied == 1
    assert intake.take(world.place)[-1].ok
    assert world.keep_tree() == GOOD


def test_a_short_file_is_damaged(world: World) -> None:
    world.send()
    path = world.batch_file(SESSION)
    path.write_bytes(path.read_bytes()[:-1])
    assert state(intake.take(world.place)[-1]) == intake.DAMAGED


def test_a_file_that_grew_on_its_way_is_kept_as_listed(world: World) -> None:
    """rsync copies the file as it is then, which may be longer than the list says."""
    world.send()
    path = world.batch_file(SESSION)
    path.write_bytes(path.read_bytes() + b'{"half a li')
    assert intake.take(world.place)[-1].ok
    assert world.kept(SESSION) == GOOD[SESSION]
    kept = world.place / "keep/.claude" / SESSION
    assert kept.stat().st_mtime_ns == (world.home / SESSION).stat().st_mtime_ns


@pytest.mark.parametrize("damage", [b"", b"{", b"[]", b'{"format": 1}', b'{"format": 99}'])
def test_a_damaged_list_keeps_nothing_and_everything_comes_again(
    world: World, damage: bytes
) -> None:
    world.send()
    (path,) = (world.place / "drop").glob("batch-*/list.json")
    path.write_bytes(damage)
    receipt = intake.take(world.place)[-1]
    assert (receipt.ok, receipt.held) == (False, 0)
    assert receipt.error
    assert world.send().copied == len(GOOD)
    assert intake.take(world.place)[-1].ok
    assert world.keep_tree() == GOOD


def bad_batch(world: World, rows: list[tuple[str, bytes]], batch: str = "") -> Path:
    """A batch written by hand, as someone holding the machine's key could."""
    name = batch or "batch-20260101T000000000000Z-abcdef"
    folder = world.place / "drop" / name
    listed: list[Row] = []
    for path, data in rows:
        target = folder / "files" / path
        if ".." not in path and not path.startswith("/") and "\n" not in path:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        listed.append(
            {"path": path, "size": len(data), "sha256": store.sha256_hex(data), "mtime_ns": 1}
        )
    folder.mkdir(parents=True, exist_ok=True)
    made: Row = {
        "format": 1,
        "batch": name,
        "made": "2026-01-01T00:00:00+00:00",
        "full": False,
        "files": listed,
        "not_sent": [],
        "unknown": [],
    }
    (folder / "list.json").write_text(json.dumps(made))
    return folder


@pytest.mark.parametrize(
    "path",
    [
        "../escaped.txt",
        ".claude/projects/../../../escaped.txt",
        "/tmp/escaped.txt",
        ".claude/projects//x.txt",
        ".claude/projects/a\nb.txt",
        ".claude/settings.json",
        ".claude/ssh/id",
        ".claude/projects/p/.credentials.json",
        "projects/x.txt",
        ".claude/paste-cache/deeper/x.txt",
        ".claude/projects",
    ],
)
def test_a_path_that_may_not_be_sent_is_refused_here_too(world: World, path: str) -> None:
    good = f".claude/{PROJECT}/good.txt"
    bad_batch(world, [(path, b"bad")] if path == ".claude/projects" else [
        (path, b"bad"), (good, b"good")
    ])
    receipt = intake.take(world.place)[-1]
    state = intake.LOGIN_FILE if path.endswith(".credentials.json") else intake.REFUSED
    assert [(row.path, row.state) for row in receipt.files] == [(path, state)]
    assert not receipt.ok
    kept = files_under(world.place / "keep") if (world.place / "keep").exists() else {}
    assert set(kept) <= {good}
    assert not (world.place.parent / "escaped.txt").exists()


def _symlink(path: Path, outside: Path) -> None:
    path.rename(path.with_name("aside"))
    path.symlink_to(outside)


def _hard_link(path: Path, outside: Path) -> None:
    os.link(path, path.with_name("aside"))


def _fifo(path: Path, outside: Path) -> None:
    path.rename(path.with_name("aside"))
    os.mkfifo(path)


@pytest.mark.parametrize("swap", [_symlink, _hard_link, _fifo])
def test_a_link_or_device_in_a_batch_is_refused(
    world: World, tmp_path: Path, swap: Callable[[Path, Path], None]
) -> None:
    outside = tmp_path / "outside"
    outside.write_bytes(b"data")
    folder = bad_batch(world, [(f".claude/{PROJECT}/x.txt", b"data")])
    swap(folder / "files/.claude" / PROJECT / "x.txt", outside)
    receipt = intake.take(world.place)[-1]
    assert [row.state for row in receipt.files] == [intake.REFUSED]
    assert outside.read_bytes() == b"data"


def test_a_linked_folder_in_a_batch_is_refused(world: World, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    folder = bad_batch(world, [(f".claude/{PROJECT}/x.txt", b"data")])
    real = folder / "files/.claude" / PROJECT
    (real / "x.txt").rename(outside / "x.txt")
    real.rmdir()
    real.symlink_to(outside)
    assert [row.state for row in intake.take(world.place)[-1].files] == [intake.REFUSED]
    assert (outside / "x.txt").exists()


def test_a_batch_whose_files_folder_is_a_link_is_refused_whole(
    world: World, tmp_path: Path
) -> None:
    rel = f".claude/{PROJECT}/x.txt"
    folder = bad_batch(world, [(rel, b"data")])
    outside = tmp_path / "another-machines-files"
    (folder / "files").rename(outside)
    (folder / "files").symlink_to(outside)
    receipt = intake.take(world.place)[-1]
    assert (receipt.ok, receipt.unlisted) == (False, ())
    assert "link" in receipt.error
    assert (outside / rel).read_bytes() == b"data"


def test_one_line_that_cannot_be_read_does_not_stop_later_batches(world: World) -> None:
    deep = b'{"session-owner": ' + b"[" * 200_000 + b"\n"
    receipt = then(world, line("a") + line("b"), line("b") + deep)
    assert not receipt.ok
    assert state(receipt) == intake.ERROR
    assert world.kept(SESSION) == line("a") + line("b")
    world.write(SESSION, line("a") + line("b") + line("c"))
    assert world.round().ok


def test_a_batch_that_cannot_be_moved_aside_does_not_stop_later_ones(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = os.replace
    world.send()
    (stuck,) = (world.place / "drop").glob("batch-*")

    def refuse(source: Path, target: Path) -> None:
        if Path(source) == stuck:
            raise PermissionError(13, "Permission denied")
        real(source, target)

    monkeypatch.setattr(os, "replace", refuse)
    store.take_write_faults()
    assert intake.take(world.place)[-1].ok
    world.write(MEMORY, b"new")
    assert world.round().ok
    assert stuck.is_dir()
    assert world.kept(MEMORY) == b"new"
    assert any(stuck.name in message for _, message in store.take_write_faults())


def test_a_batch_dated_in_the_future_does_not_end_one_on_its_way(world: World) -> None:
    bad_batch(world, [], "batch-99991231T235959999999Z-abcdef")
    on_its_way = world.place / "drop" / "batch-20260102T000000000000Z-abcdef"
    on_its_way.mkdir()
    intake.take(world.place)
    assert on_its_way.is_dir()


@pytest.mark.parametrize("file_first", [True, False])
def test_a_file_where_a_folder_is_and_the_other_way_round(
    world: World, tmp_path: Path, file_first: bool
) -> None:
    """Neither can take the other's place, so the later one is kept beside it."""
    as_file, below = f"{PROJECT}/thing", f"{PROJECT}/thing/x.txt"
    first, second = (as_file, below) if file_first else (below, as_file)
    world.write(first, b"first")
    assert world.round().ok
    (world.home / PROJECT / "thing").rename(tmp_path / "gone")
    world.write(second, b"second")
    receipt = world.round()
    assert receipt.ok
    assert state(receipt, second) == intake.CLASH
    assert world.kept(first) == b"first"
    assert beside(world, "clash", second) == [b"second"]
    assert world.round(full=True).ok


def test_names_that_differ_only_in_case_are_refused(world: World) -> None:
    one, two = f".claude/{PROJECT}/Notes.txt", f".claude/{PROJECT}/notes.txt"
    folder = bad_batch(world, [(one, b"same")])
    made = json.loads((folder / "list.json").read_text())
    made["files"].append({**made["files"][0], "path": two})
    (folder / "list.json").write_text(json.dumps(made))
    receipt = intake.take(world.place)[-1]
    assert [(row.path, row.state) for row in receipt.files] == [
        (one, intake.REFUSED),
        (two, intake.REFUSED),
    ]


def test_a_file_not_on_the_list_is_named_and_not_kept(world: World) -> None:
    folder = bad_batch(world, [(f".claude/{PROJECT}/x.txt", b"x")])
    (folder / "files/.claude" / PROJECT / "extra.txt").write_bytes(b"extra")
    receipt = intake.take(world.place)[-1]
    assert receipt.unlisted == (f".claude/{PROJECT}/extra.txt",)
    assert f"{PROJECT}/extra.txt" not in world.keep_tree()


# --- the line test ---------------------------------------------------------------------


def then(world: World, first: bytes, second: bytes, rel: str = SESSION) -> intake.Receipt:
    world.write(rel, first)
    world.round()
    world.write(rel, second)
    return world.round()


def test_a_grown_session_takes_the_place(world: World) -> None:
    receipt = then(world, line("a"), line("a") + line("b"))
    assert receipt.ok
    assert world.kept(SESSION) == line("a") + line("b")
    assert not (world.place / "older").exists()


def test_a_trimmed_session_is_held_and_not_stored(world: World) -> None:
    whole = owner() + line("a") + owner() + line("b")
    receipt = then(world, whole, line("a") + line("b"))
    assert receipt.ok
    assert state(receipt) == intake.TRIMMED
    assert world.kept(SESSION) == whole
    assert world.send().listed == 0
    intake.take(world.place)
    full = world.round(full=True)
    assert full.ok
    assert state(full) == intake.TRIMMED


def test_the_copy_with_the_owner_lines_takes_the_place_of_the_one_without(world: World) -> None:
    whole = owner() + line("a")
    receipt = then(world, line("a"), whole)
    assert receipt.ok
    assert world.kept(SESSION) == whole


def test_a_trimmed_session_with_one_new_short_line_wins(world: World) -> None:
    """Fewer bytes, more said: length does not matter."""
    whole = owner() + owner() + line("a")
    after = line("a") + line("b")
    assert len(after) < len(whole)
    assert then(world, whole, after).ok
    assert world.kept(SESSION) == after


def test_a_trimmed_session_stays_held_after_the_kept_one_grows(world: World) -> None:
    whole = owner() + line("a")
    then(world, whole, line("a"))
    world.write(SESSION, line("a") + line("b"))
    assert world.round().ok
    world.write(SESSION, line("a"))
    receipt = world.round()
    assert state(receipt) == intake.SHORTER
    assert world.kept(SESSION) == line("a") + line("b")
    assert world.round(full=True).ok


def test_a_session_that_lost_lines_does_not_replace_the_fuller_one(world: World) -> None:
    whole = line("a") + line("b")
    receipt = then(world, whole, line("b"))
    assert receipt.ok
    assert state(receipt) == intake.SHORTER
    assert world.kept(SESSION) == whole


def test_two_copies_with_lines_of_their_own_are_both_kept(world: World) -> None:
    receipt = then(world, line("a") + line("b"), line("a") + line("c"))
    assert receipt.ok
    assert state(receipt) == intake.CLASH
    assert world.kept(SESSION) == line("a") + line("b")
    assert beside(world, "clash", SESSION) == [line("a") + line("c")]
    full = world.round(full=True)
    assert full.ok
    assert state(full) == intake.CLASH
    # The other copy grows: it is still one clash, not two.
    world.write(SESSION, line("a") + line("c") + line("d"))
    assert world.round().ok
    assert beside(world, "clash", SESSION) == [line("a") + line("c") + line("d")]


def test_a_repeated_line_counts_each_time(world: World) -> None:
    receipt = then(world, line("a") + line("a"), line("a") + line("b"))
    assert state(receipt) == intake.CLASH


def test_a_line_cut_in_half_is_not_a_line_of_its_own(world: World) -> None:
    """The first send caught a line half written, and a trim came before the next."""
    half = owner() + line("a") + line("b")[:20]
    receipt = then(world, half, line("a") + line("b") + line("c"))
    assert receipt.ok
    assert state(receipt) is None
    assert world.kept(SESSION) == line("a") + line("b") + line("c")


def test_history_only_grows_too(world: World) -> None:
    receipt = then(world, line("a") + line("b"), line("a"), "history.jsonl")
    assert state(receipt, "history.jsonl") == intake.SHORTER


# --- every other file: the newest wins, the older one is kept beside it ----------------


def test_a_shorter_memory_file_wins_and_the_older_one_is_kept(world: World) -> None:
    receipt = then(world, b"long notes\n" * 9, b"short\n", MEMORY)
    assert receipt.ok
    assert world.kept(MEMORY) == b"short\n"
    assert b"long notes\n" * 9 in beside(world, "older", MEMORY)


def test_a_memory_file_that_ends_in_jsonl_is_still_memory(world: World) -> None:
    rel = f"{PROJECT}/memory/list.jsonl"
    then(world, line("a") + line("b"), line("a"), rel)
    assert world.kept(rel) == line("a")


def test_a_file_removed_on_the_machine_stays_here(world: World, tmp_path: Path) -> None:
    world.round()
    (world.home / "projects").rename(tmp_path / "wiped")
    assert world.round(full=True).ok
    assert world.keep_tree() == GOOD


def test_the_kept_file_has_the_machines_date(world: World) -> None:
    source = world.home / SESSION
    os.utime(source, ns=(1_700_000_000_123_456_789, 1_700_000_000_123_456_789))
    world.round()
    kept = world.place / "keep/.claude" / SESSION
    assert kept.stat().st_mtime_ns == source.stat().st_mtime_ns


# --- a packed session ------------------------------------------------------------------


def test_a_packed_session_is_still_one_session(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    """Sent plain, dated back 15 days, packed, sent again. ccw cannot read a packed
    file, so it is kept beside the plain one; a real sweep still files one session."""
    world = World(tmp_path / "machine/.claude", tmp_path / "server", tmp_path / "note")
    data = basic_session(session_id=UUID_A)
    plain = world.write(SESSION, data)
    old = plain.stat().st_mtime_ns - 15 * 24 * 3600 * 10**9
    os.utime(plain, ns=(old, old))
    world.round()
    packed = b"\x28\xb5\x2f\xfd not really packed"
    plain.rename(tmp_path / "packed-away")
    world.write(f"{SESSION}.zst", packed)
    os.utime(world.home / f"{SESSION}.zst", ns=(old, old))
    assert world.round().ok
    assert world.send().listed == 0
    assert (world.kept(SESSION), world.kept(f"{SESSION}.zst")) == (data, packed)

    archive = tmp_path / "archive"
    configure(ccw_env, archive, keep_objects=False)
    config = Path(ccw_env["HOME"]) / ".config/cc-warehouse/config.toml"
    projects = world.place / "keep/.claude/projects"
    config.write_text(config.read_text() + f'extra_sources = ["{projects}"]\n')
    for _ in range(2):
        result = run_cli(["sweep", "--quiet"])
        assert result.code == 0, result.err
    named = [p for p in archive.rglob(f"{UUID_A}.jsonl") if "_not-sessions" not in p.parts]
    assert len(named) == 1
    assert named[0].read_bytes() == data


def test_two_packed_copies_of_one_session_are_both_kept(world: World) -> None:
    receipt = then(world, b"packed one", b"packed two", f"{SESSION}.zst")
    assert receipt.ok
    assert state(receipt, f"{SESSION}.zst") == intake.CLASH
    assert world.kept(f"{SESSION}.zst") == b"packed one"
    assert beside(world, "clash", f"{SESSION}.zst") == [b"packed two"]


# --- order, cuts and the receipt -------------------------------------------------------


def test_batches_are_taken_in_the_order_they_were_sent(world: World) -> None:
    world.write(MEMORY, b"one")
    world.send()
    world.write(MEMORY, b"two!")
    world.send()
    assert [receipt.ok for receipt in intake.take(world.place)] == [True, True]
    assert world.kept(MEMORY) == b"two!"


def test_everything_is_on_the_disk_before_the_receipt(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []
    real = store.atomic_write

    def watched(path: Path, data: bytes, *, check: bool = False) -> None:
        order.append(path.name)
        real(path, data, check=check)

    world.send()
    monkeypatch.setattr(store, "atomic_write", watched)
    monkeypatch.setattr(os, "sync", lambda: order.append("sync"))
    intake.take(world.place)
    at = order.index(intake.RECEIPT_FILE)
    assert order[at - 1] == "sync"
    assert order[at + 1 :] == ["sync"]


def test_the_receipt_names_the_trimmed_copy_with_its_size_and_date(world: World) -> None:
    receipt = then(world, owner() + line("a"), line("a"))
    (row,) = receipt.files
    source = (world.home / SESSION).stat()
    assert (row.size, row.mtime_ns) == (source.st_size, source.st_mtime_ns)
    saved = json.loads(intake.receipt_bytes(world.place) or b"")
    assert saved["receipts"][-1]["batch"] == receipt.batch


def test_a_receipt_names_nothing_that_was_not_in_its_batch(world: World) -> None:
    then(world, owner() + line("a"), line("a"))
    world.write(SESSION, line("b"))
    world.write(MEMORY, b"short")
    world.round()
    (world.place / "keep/.claude" / MEMORY).rename(world.place / "taken-away")
    world.round(full=True)
    folder = bad_batch(world, [(f".claude/{PROJECT}/x.txt", b"x"), ("../out", b"y")])
    (folder / "files/.claude" / PROJECT / "extra.txt").write_bytes(b"extra")
    intake.take(world.place)
    saved = json.loads(intake.receipt_bytes(world.place) or b"")["receipts"]
    assert len(saved) == 5
    named = 0
    for receipt in saved:
        batch = world.place / "done" / receipt["batch"]
        own = {row["path"] for row in json.loads((batch / "list.json").read_text())["files"]}
        inside = set(files_under(batch / "files"))
        told = {row["path"] for row in receipt["files"]}
        assert told <= own
        assert set(receipt["unlisted"]) <= inside
        named += len(told)
    assert named >= 4


def test_two_intakes_never_run_at_once(world: World) -> None:
    world.send()
    world.place.mkdir(exist_ok=True)
    assert store.acquire_lock(world.place, intake.LOCK)
    try:
        with pytest.raises(send.Busy):
            intake.take(world.place)
    finally:
        store.release_lock(world.place, intake.LOCK)
    assert intake.take(world.place)[-1].ok


class Cut(BaseException):
    """The power goes: nothing in the code may catch this."""


def cut_at(monkeypatch: pytest.MonkeyPatch, step: int, after: bool) -> list[int]:
    """Stop at the `step`th change to the disk, before it or just after it."""
    seen = [0]

    def wrap(real: Callable[..., object]) -> Callable[..., object]:
        def run(*args: object, **kwargs: object) -> object:
            # A real cut frees the lock with the process; one inside this process
            # would hold it for ever.
            if "locks" in Path(str(args[0])).parts:
                return real(*args, **kwargs)
            seen[0] += 1
            mine = seen[0]
            if mine == step and not after:
                raise Cut
            out = real(*args, **kwargs)
            if mine == step:
                raise Cut
            return out

        return run

    for name in ("replace", "link", "utime"):
        monkeypatch.setattr(os, name, wrap(getattr(os, name)))
    return seen


@pytest.mark.parametrize("after", [False, True])
def test_a_cut_at_any_step_loses_nothing_and_doubles_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after: bool
) -> None:
    """The second day of a machine: one session grew, one was trimmed, one clashes,
    a memory file shrank. Cut the send or the intake at each step, then run again."""
    other = SESSION.replace("aaaaaaaa", "bbbbbbbb")
    third = SESSION.replace("aaaaaaaa", "cccccccc")
    first = {
        SESSION: line("a"),
        other: owner() + line("a"),
        third: line("a") + line("b"),
        MEMORY: b"long notes",
    }
    second = {
        SESSION: line("a") + line("b"),
        other: line("a"),
        third: line("a") + line("c"),
        MEMORY: b"short",
    }
    want = {**GOOD, **second, other: first[other], third: first[third]}
    step, finished = 0, False
    while not finished:
        step += 1
        root = tmp_path / str(step)
        world = World(root / "home/.claude", root / "server", root / "note")
        for rel, data in {**GOOD, **first}.items():
            world.write(rel, data)
        assert world.round().ok
        for rel, data in second.items():
            world.write(rel, data)
        with monkeypatch.context() as patch:
            seen = cut_at(patch, step, after)
            try:
                world.round()
            except Cut:
                pass
            finished = seen[0] < step
        world.round()
        assert world.round().ok, f"cut at step {step}"
        assert world.round(full=True).ok, f"cut at step {step}"
        assert world.keep_tree() == want, f"cut at step {step}"
        assert beside(world, "clash", third) == [second[third]], f"cut at step {step}"
        assert beside(world, "older", MEMORY) == [first[MEMORY]], f"cut at step {step}"
        assert list((world.place / "drop").iterdir()) == [], f"cut at step {step}"
        saved = json.loads(intake.receipt_bytes(world.place) or b"")["receipts"]
        batches = [receipt["batch"] for receipt in saved]
        assert len(set(batches)) == len(batches), f"cut at step {step}"
        assert {rel: (world.home / rel).read_bytes() for rel in second} == second
    assert step > 10


def test_neither_module_can_delete() -> None:
    for module in (send, intake):
        text = Path(str(module.__file__)).read_text(encoding="utf-8")
        assert not re.search(r"\b(unlink|rmdir|rmtree|removedirs)\b|os\.remove\b", text)
