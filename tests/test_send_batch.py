"""Oracle tests: what a machine sends, and what it never sends (#11540, stage 2).

Everything here is made up, inside the test's own folder."""

import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import pytest

from cc_warehouse import intake, send, store

UUID_A = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa"
UUID_F = "ffffffff-1111-4111-8111-ffffffffffff"
PROJECT = "projects/-home-alice-widget"
SESSION = f"{PROJECT}/{UUID_A}.jsonl"
PASTE = "0123456789abcdef"
Row = dict[str, object]


def line(text: str) -> bytes:
    return json.dumps({"type": "user", "sessionId": UUID_A, "text": text}).encode() + b"\n"


def owner(account: str = "one") -> bytes:
    """The line claude-switcher takes out of a transcript."""
    row = {
        "type": "session-owner",
        "sessionId": UUID_A,
        "accountUuid": account,
        "organizationUuid": "org",
    }
    return json.dumps(row).encode() + b"\n"


def delta(real: str, copy: str | None) -> bytes:
    """One of the two lines that say which file a file-history copy is of."""
    row = {
        "type": "file-history-delta",
        "trackingPath": real,
        "backup": {"backupFileName": copy, "version": 1},
    }
    return json.dumps(row).encode() + b"\n"


def snapshot(real: str, copy: str) -> bytes:
    """The other one."""
    tracked = {real: {"backupFileName": copy, "version": 1}}
    row = {"type": "file-history-snapshot", "snapshot": {"trackedFileBackups": tracked}}
    return json.dumps(row).encode() + b"\n"


@dataclass(frozen=True)
class World:
    home: Path
    place: Path
    note: Path

    def write(self, rel: str, data: bytes) -> Path:
        path = self.home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def send(self, *, full: bool = False, moving: bool = False, **limits: Any) -> send.Sent:
        """One send. Whatever happens in it, the source is as it was: same names,
        sizes, dates and bytes (`moving`: the test itself changes it meanwhile)."""
        before = source_state(self.home)
        try:
            return send.send(
                [send.Home(".claude", self.home)],
                self.place / "drop",
                self.note,
                receipt=intake.receipt_bytes(self.place),
                full=full,
                **limits,
            )
        finally:
            assert moving or source_state(self.home) == before

    def round(self, *, full: bool = False, moving: bool = False) -> intake.Receipt:
        """One send and one intake; the receipt of the last batch."""
        self.send(full=full, moving=moving)
        return intake.take(self.place)[-1]

    def kept(self, rel: str) -> bytes:
        return (self.place / "keep/.claude" / rel).read_bytes()

    def keep_tree(self) -> dict[str, bytes]:
        return files_under(self.place / "keep/.claude")

    def lists(self) -> list[Row]:
        found = sorted((self.place / "drop").glob("batch-*/list.json"))
        return [cast(Row, json.loads(path.read_bytes())) for path in found]

    def batch_file(self, rel: str) -> Path:
        (found,) = (self.place / "drop").glob(f"batch-*/files/.claude/{rel}")
        return found


def source_state(root: Path) -> dict[str, tuple[int, int, bytes]]:
    out: dict[str, tuple[int, int, bytes]] = {}
    for path in sorted(root.rglob("*")):
        found = path.lstat()
        plain = path.is_file() and not path.is_symlink() and os.access(path, os.R_OK)
        out[str(path)] = (
            found.st_size,
            found.st_mtime_ns,
            path.read_bytes() if plain else b"",
        )
    return out


def files_under(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file() and not store.is_temp_name(path.name)
    }


def listed(batch: Row) -> list[str]:
    return [str(row["path"]) for row in cast(list[Row], batch["files"])]


GOOD: dict[str, bytes] = {
    SESSION: line("hello"),
    f"{PROJECT}/{UUID_A}/subagents/agent-1.jsonl": line("sub"),
    f"{PROJECT}/{UUID_A}/tool-results/a b.txt": b"a name with a space",
    f"{PROJECT}/memory/MEMORY.md": b"# notes\n",
    f"{PROJECT}/{UUID_F}.jsonl": delta("/home/alice/widget/a.py", "abc@v1"),
    f"file-history/{UUID_F}/abc@v1": b"old code",
    f"paste-cache/{PASTE}.txt": b"pasted",
    f"todos/{UUID_A}-agent-{UUID_A}.json": b"[]",
    "history.jsonl": json.dumps(
        {"sessionId": UUID_A, "pastedContents": {"1": {"id": 1, "contentHash": PASTE}}}
    ).encode()
    + b"\n",
}


@pytest.fixture()
def world(tmp_path: Path) -> World:
    made = World(tmp_path / "home/.claude", tmp_path / "server", tmp_path / "note")
    for rel, data in GOOD.items():
        made.write(rel, data)
    return made


# --- the send list's three tests -------------------------------------------------------


def test_only_the_five_places_arrive(world: World, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private.txt").write_bytes(b"private")
    for rel in (".credentials.json", "settings.json", "ssh/id_ed25519", "brand-new/x.txt"):
        world.write(rel, b"never sent")
    (world.home / PROJECT / "link.jsonl").symlink_to(outside / "private.txt")
    (world.home / PROJECT / "linked-folder").symlink_to(outside)
    receipt = world.round()
    assert receipt.ok
    assert world.keep_tree() == GOOD
    assert b"never sent" not in b"".join(files_under(world.place).values())


def test_a_link_is_named_and_not_followed(world: World, tmp_path: Path) -> None:
    (tmp_path / "secret").write_bytes(b"secret")
    (world.home / PROJECT / "link.jsonl").symlink_to(tmp_path / "secret")
    sent = world.send()
    assert [(row.path, row.why) for row in sent.not_sent] == [
        (f".claude/{PROJECT}/link.jsonl", send.LINK)
    ]


def test_a_place_that_is_a_link_is_not_followed(world: World, tmp_path: Path) -> None:
    real = tmp_path / "elsewhere"
    (world.home / "todos").rename(real)
    (world.home / "todos").symlink_to(real)
    sent = world.send()
    assert (".claude/todos", send.LINK) in [(row.path, row.why) for row in sent.not_sent]
    assert not [path for path in listed(world.lists()[0]) if "todos" in path]


@pytest.mark.parametrize(
    "name",
    [
        ".credentials.json",
        "credentials-old.json",
        "auth.json",
        "server.pem",
        "SERVER.PEM",
        "my.key",
        "cert.p12",
        "id_rsa",
        "id_ed25519.pub",
        "id_ecdsa",
        ".netrc",
        ".env",
        ".env.local",
    ],
)
def test_a_login_file_inside_projects_is_refused_and_named(world: World, name: str) -> None:
    world.write(f"{PROJECT}/{name}", b"a login")
    sent = world.send()
    assert [(row.path, row.why) for row in sent.not_sent] == [
        (f".claude/{PROJECT}/{name}", send.REFUSED_NAME)
    ]
    assert world.lists()[0]["not_sent"] == [
        {"path": f".claude/{PROJECT}/{name}", "why": send.REFUSED_NAME, "count": 1}
    ]
    assert intake.take(world.place)[0].ok
    assert world.keep_tree() == GOOD


def test_an_unknown_folder_is_named_once(world: World) -> None:
    world.write("brand-new/x.txt", b"x")
    world.write("plugins/x.txt", b"known, and never sent")
    assert world.send().unknown == (".claude/brand-new",)
    assert world.send().unknown == ()


# --- file-history: the copies Claude kept of files it changed ---------------------------


@pytest.mark.parametrize("shape", [delta, snapshot])
def test_a_copy_goes_by_the_real_name_of_its_file(
    world: World, shape: Callable[[str, str], bytes]
) -> None:
    lines = shape("/home/alice/widget/b.py", "good@v1") + shape("/home/alice/w/.env", "bad@v1")
    world.write(f"{PROJECT}/{UUID_F}.jsonl", GOOD[f"{PROJECT}/{UUID_F}.jsonl"] + lines)
    world.write(f"file-history/{UUID_F}/good@v1", b"code")
    world.write(f"file-history/{UUID_F}/bad@v1", b"PASSWORD=1")
    sent = world.send()
    assert sent.not_sent == (send.NotSent(".claude/file-history", send.REFUSED_REAL_NAME, 1),)
    assert intake.take(world.place)[-1].ok
    copies = {path for path in world.keep_tree() if path.startswith("file-history/")}
    assert copies == {f"file-history/{UUID_F}/abc@v1", f"file-history/{UUID_F}/good@v1"}
    assert b"PASSWORD" not in b"".join(files_under(world.place).values())


def test_a_copy_that_was_ever_a_login_file_stays_home(world: World) -> None:
    both = snapshot("/home/alice/a.txt", "x@v1") + delta("C:\\alice\\.env.local", "x@v1")
    world.write(f"{PROJECT}/{UUID_F}.jsonl", GOOD[f"{PROJECT}/{UUID_F}.jsonl"] + both)
    world.write(f"file-history/{UUID_F}/x@v1", b"x")
    assert [row.why for row in world.send().not_sent] == [send.REFUSED_REAL_NAME]


def test_a_copy_no_transcript_names_is_counted(world: World) -> None:
    world.write(f"{PROJECT}/{UUID_F}.jsonl", GOOD[f"{PROJECT}/{UUID_F}.jsonl"] + delta("a", None))
    world.write(f"file-history/{UUID_F}/stray@v1", b"x")
    world.write("file-history/no-such-session/y@v1", b"y")
    assert world.send().not_sent == (send.NotSent(".claude/file-history", send.UNNAMED, 2),)
    assert world.lists()[0]["not_sent"] == [
        {"path": ".claude/file-history", "why": send.UNNAMED, "count": 2}
    ]


def test_the_copies_of_a_packed_session_are_counted_not_named(world: World) -> None:
    packed = "eeeeeeee-1111-4111-8111-eeeeeeeeeeee"
    world.write(f"{PROJECT}/{packed}.jsonl.zst", b"packed")
    for number in range(3):
        world.write(f"file-history/{packed}/x@v{number}", b"x")
    assert world.send().not_sent == (send.NotSent(".claude/file-history", send.PACKED, 3),)


def test_a_copy_is_sent_once_its_transcript_names_it(world: World) -> None:
    world.write(f"file-history/{UUID_F}/new@v1", b"new")
    assert world.round().ok
    assert f"file-history/{UUID_F}/new@v1" not in world.keep_tree()
    transcript = GOOD[f"{PROJECT}/{UUID_F}.jsonl"] + delta("/home/alice/n.py", "new@v1")
    world.write(f"{PROJECT}/{UUID_F}.jsonl", transcript)
    assert world.round().ok
    assert world.kept(f"file-history/{UUID_F}/new@v1") == b"new"


# --- the list and the batch ------------------------------------------------------------


def test_a_paste_no_session_names_stays_home(world: World) -> None:
    world.write("paste-cache/ffffffffffffffff.txt", b"nobody points at me")
    world.round()
    assert world.keep_tree() == GOOD


def test_a_control_character_in_a_name_is_refused(world: World) -> None:
    world.write(f"{PROJECT}/a\nb.txt", b"x")
    assert [row.why for row in world.send().not_sent] == [send.BAD_PATH]


def test_the_list_is_written_last(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []
    real = store.atomic_write

    def watched(path: Path, data: bytes, *, check: bool = False) -> None:
        if world.place in path.parents:
            order.append(path.name)
        real(path, data, check=check)

    monkeypatch.setattr(store, "atomic_write", watched)
    world.send()
    assert order[-1] == "list.json"
    assert order.count("list.json") == 1
    assert len(order) == len(GOOD) + 1


def test_a_day_with_nothing_new_sends_an_empty_list(world: World) -> None:
    world.round()
    sent = world.send()
    assert (sent.listed, sent.copied, len(sent.batches)) == (0, 0, 1)
    assert world.lists()[-1]["files"] == []
    receipt = intake.take(world.place)[-1]
    assert (receipt.ok, receipt.listed) == (True, 0)


def test_every_send_has_a_new_batch_name(world: World) -> None:
    names = [name for _ in range(5) for name in world.send().batches]
    assert len(set(names)) == 5
    assert names == sorted(names)
    # What the server's gate accepts as a batch's name.
    assert all(re.fullmatch(r"batch-[A-Za-z0-9-]{8,80}", name) for name in names)


def test_a_send_is_cut_into_batches_of_a_limited_size(world: World) -> None:
    big = world.write(f"{PROJECT}/{UUID_A}/tool-results/big.txt", b"x" * 5000)
    sent = world.send(max_bytes=1000, max_files=3)
    batches = [listed(batch) for batch in world.lists()]
    assert len(sent.batches) == len(batches)
    assert all(len(batch) <= 3 for batch in batches)
    alone = [batch for batch in batches if any(path.endswith(big.name) for path in batch)]
    assert [len(batch) for batch in alone] == [1]
    receipts = intake.take(world.place)
    assert len(receipts) == len(batches)
    assert all(receipt.ok for receipt in receipts)
    assert len(world.keep_tree()) == len(GOOD) + 1


def test_a_waiting_batch_is_not_sent_twice(world: World) -> None:
    world.send()
    assert world.send().listed == 0


def test_a_batch_with_no_receipt_in_36_hours_is_sent_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.send()
    later = send.now() + send.WAITING_LIMIT
    monkeypatch.setattr(send, "now", lambda: later)
    assert world.send().copied == len(GOOD)


def test_a_full_send_lists_every_file_and_copies_only_new_ones(world: World) -> None:
    world.round()
    world.write(f"{PROJECT}/memory/new.md", b"new")
    sent = world.send(full=True)
    assert (sent.listed, sent.copied) == (len(GOOD) + 1, 1)
    receipt = intake.take(world.place)[-1]
    assert (receipt.ok, receipt.full, receipt.held) == (True, True, len(GOOD) + 1)


def test_a_full_send_finds_bytes_changed_behind_the_same_size_and_date(world: World) -> None:
    rel = f"{PROJECT}/memory/MEMORY.md"
    world.round()
    path = world.home / rel
    before = path.stat()
    path.write_bytes(b"x" * before.st_size)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert world.round().listed == 0
    assert world.round(full=True).ok
    assert world.kept(rel) == path.read_bytes()


def test_a_lost_note_only_sends_again(world: World) -> None:
    world.round()
    (world.note / send.NOTE_FILE).write_bytes(b"not json")
    before = world.keep_tree()
    assert world.send().copied == len(GOOD)
    assert intake.take(world.place)[-1].ok
    assert world.keep_tree() == before


def test_a_wrong_note_is_caught_by_the_next_full_send(world: World) -> None:
    """The Mac believes a file is there; the server says it is not."""
    world.round()
    lost = world.place / "keep/.claude" / SESSION
    lost.rename(world.place / "taken-away")
    assert world.send().listed == 0
    intake.take(world.place)
    receipt = world.round(full=True)
    assert not receipt.ok
    assert [(row.path, row.state) for row in receipt.files] == [
        (f".claude/{SESSION}", intake.MISSING)
    ]
    assert world.round().ok
    assert world.kept(SESSION) == GOOD[SESSION]


def test_a_receipt_for_another_list_confirms_nothing(world: World) -> None:
    world.send()
    (path,) = (world.place / "drop").glob("batch-*/list.json")
    changed = cast(Row, json.loads(path.read_bytes()))
    changed["files"] = cast(list[Row], changed["files"])[:1]
    path.write_text(json.dumps(changed))
    intake.take(world.place)
    assert world.send().copied == len(GOOD)


def test_a_receipt_that_could_not_use_the_list_confirms_nothing(world: World) -> None:
    sent = world.send()
    (path,) = (world.place / "drop").glob("batch-*/list.json")
    row: Row = {
        "batch": sent.batches[0],
        "list_sha256": store.sha256_hex(path.read_bytes()),
        "error": "a list of a format this server does not know",
        "files": [],
    }
    (world.place / intake.RECEIPT_FILE).write_text(json.dumps({"receipts": [row]}))
    assert world.send().copied == len(GOOD)


# --- the sender's failures -------------------------------------------------------------


def after_listing(monkeypatch: pytest.MonkeyPatch, act: Callable[[], object]) -> None:
    """Run `act` once, between the list being made and the first copy."""
    real = store.atomic_write
    done: list[bool] = []

    def first(path: Path, data: bytes, *, check: bool = False) -> None:
        if not done:
            done.append(True)
            act()
        real(path, data, check=check)

    monkeypatch.setattr(store, "atomic_write", first)


def test_a_file_that_grows_during_the_copy(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    path = world.home / SESSION
    after_listing(monkeypatch, lambda: path.write_bytes(line("hello") + line("more")))
    assert world.round(moving=True).ok
    assert world.kept(SESSION) == line("hello")
    assert world.round().ok
    assert world.kept(SESSION) == line("hello") + line("more")


def test_a_file_gone_before_its_copy_is_named(
    world: World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = world.home / f"todos/{UUID_A}-agent-{UUID_A}.json"
    after_listing(monkeypatch, lambda: path.rename(tmp_path / "gone"))
    sent = world.send(moving=True)
    assert [(row.path, row.why) for row in sent.not_sent] == [
        (f".claude/todos/{path.name}", send.GONE)
    ]
    assert intake.take(world.place)[-1].ok


def test_a_file_swapped_for_a_link_before_its_copy_is_not_followed(
    world: World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = world.home / f"todos/{UUID_A}-agent-{UUID_A}.json"
    (tmp_path / "secret").write_bytes(b"[]")

    def swap() -> None:
        path.rename(tmp_path / "moved")
        path.symlink_to(tmp_path / "secret")

    after_listing(monkeypatch, swap)
    assert [row.why for row in world.send(moving=True).not_sent] == [send.LINK]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
def test_an_unreadable_file_is_named_and_the_rest_go_on(world: World) -> None:
    path = world.home / SESSION
    path.chmod(0)
    try:
        sent = world.send()
    finally:
        path.chmod(0o600)
    assert [(row.path, row.why) for row in sent.not_sent] == [
        (f".claude/{SESSION}", send.UNREADABLE)
    ]
    assert sent.copied == len(GOOD) - 1


def test_a_home_that_is_not_there_is_named(world: World) -> None:
    sent = send.send(
        [send.Home(".claude", world.home), send.Home(".other", world.home / "nowhere")],
        world.place / "drop",
        world.note,
        receipt=None,
    )
    assert [(row.path, row.why) for row in sent.not_sent] == [(".other", send.UNREADABLE)]


def test_a_full_drop_folder_fails_the_send_and_says_so(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = store.atomic_write
    calls: list[Path] = []

    def full(path: Path, data: bytes, *, check: bool = False) -> None:
        calls.append(path)
        if len(calls) == 3:
            raise OSError(28, "No space left on device")
        real(path, data, check=check)

    with monkeypatch.context() as patch:
        patch.setattr(store, "atomic_write", full)
        with pytest.raises(OSError, match="No space"):
            world.send()
    assert world.lists() == []
    assert world.send().copied == len(GOOD)


def test_a_name_too_long_to_copy_does_not_stop_the_rest(world: World) -> None:
    """Legal on the machine, but with the temporary ending a copy needs, too long."""
    rel = f"{PROJECT}/{'n' * 250}"
    world.write(rel, b"x")
    sent = world.send()
    assert [(row.path, row.why) for row in sent.not_sent] == [
        (f".claude/{rel}", send.LONG_NAME)
    ]
    assert sent.copied == len(GOOD)


def test_a_history_line_nested_too_deep_does_not_stop_the_send(world: World) -> None:
    nested = b'{"sessionId": "x", "pastedContents": ' + b"[" * 200_000 + b"\n"
    world.write("history.jsonl", GOOD["history.jsonl"] + nested)
    sent = world.send()
    assert [(row.path, row.why) for row in sent.not_sent] == [
        (".claude/paste-cache", send.UNREADABLE)
    ]
    assert sent.copied == len(GOOD) - 1


def test_the_second_send_waits_for_the_first(world: World) -> None:
    assert store.acquire_lock(world.note, send.LOCK)
    try:
        with pytest.raises(send.Busy):
            world.send(wait_seconds=0)
    finally:
        store.release_lock(world.note, send.LOCK)
    assert world.send().copied == len(GOOD)


def test_two_homes_stay_apart(world: World, tmp_path: Path) -> None:
    second = tmp_path / "home/.claude_v2"
    (second / PROJECT).mkdir(parents=True)
    (second / SESSION).write_bytes(line("the other home"))
    send.send(
        [send.Home(".claude", world.home), send.Home(".claude_v2", second)],
        world.place / "drop",
        world.note,
        receipt=None,
    )
    assert intake.take(world.place)[-1].ok
    assert world.keep_tree() == GOOD
    assert (world.place / "keep/.claude_v2" / SESSION).read_bytes() == line("the other home")


@pytest.mark.parametrize("name", ["", ".", "..", "a/b"])
def test_a_home_name_is_one_plain_name(name: str, tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        send.Home(name, tmp_path)
