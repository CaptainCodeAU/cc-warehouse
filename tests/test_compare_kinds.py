"""Oracle tests: the nightly compare of two archives (#11540, stage 2): each harmless
kind is named, and nothing else is ever called harmless.

Every archive here is made up, inside the test's own folder. What the machine sent goes
through the real sender and the real intake, so a proof is the real one."""

import json
import os
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_send_batch import owner, snapshot

from cc_warehouse import archive, compare, intake, render, send, store
from cc_warehouse.owner_lines import has_every_line
from conftest import basic_session, entry, jsonl, mark_archive, subagent_meta, subagent_session

UUID = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa"
OTHER = "bbbbbbbb-1111-4111-8111-bbbbbbbbbbbb"
LABEL = "widget"
FOLDER = f"{LABEL}/20260105-100000+0000_{UUID}"
OTHER_FOLDER = f"{LABEL}/20260105-100000+0000_{OTHER}"
PROJECT = "projects/-home-alice-widget"
AGENT = "a94d30c1d877f964d"
AGENT_DIR = f"{FOLDER}/subagents/20260507-040000+0000_{AGENT}"
FIRST_NIGHT = datetime(2026, 1, 10, 2, 0, tzinfo=UTC)
MARKER = "_archive-root.json"
SNAPSHOTS = "_not-sessions/history-jsonl-snapshots"


def more(text: str, session: str = UUID) -> bytes:
    return jsonl(entry("user", text, "2026-01-05T11:00:00.000Z", session_id=session))


def typed(text: str, session: str = UUID, paste: str = "") -> bytes:
    pasted = {"1": {"id": 1, "contentHash": paste}} if paste else {}
    row = {"display": text, "sessionId": session, "pastedContents": pasted}
    return json.dumps(row).encode() + b"\n"


def squeeze(path: Path) -> bytes:
    """Stands in for a zstd reader, which Python 3.13 has none of."""
    try:
        return zlib.decompress(path.read_bytes())
    except zlib.error as exc:
        raise ValueError(str(exc)) from exc


@dataclass
class Pair:
    """The two archives, the machine, and its folder on the server."""

    top: Path
    clock: list[datetime]
    mac: Path = field(init=False)
    server: Path = field(init=False)
    home: Path = field(init=False)
    place: Path = field(init=False)
    state: Path = field(init=False)

    def __post_init__(self) -> None:
        self.mac = mark_archive(self.top / "mac")
        self.write(self.mac, MARKER, (self.mac / MARKER).read_bytes())  # with a set date
        self.server = self.top / "server"
        self.same_marker()
        self.home = self.top / "home/.claude"
        self.place = self.top / "place"
        self.state = self.top / "state"
        self.session(basic_session(session_id=UUID))

    def same_marker(self) -> None:
        """The server's archive began as a copy of the Mac's, so its marker is the same."""
        self.write(self.server, MARKER, (self.mac / MARKER).read_bytes())

    def write(self, root: Path, rel: str, data: bytes) -> Path:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        os.utime(path, (1_700_000_000, 1_700_000_000))
        return path

    def both(self, rel: str, data: bytes) -> None:
        self.write(self.mac, rel, data)
        self.write(self.server, rel, data)

    def session(
        self, mac: bytes | None, server: bytes | None = None, session: str = UUID
    ) -> None:
        """A session's folder as ccw writes it, on one side or both."""
        for root, data in ((self.mac, mac), (self.server, server or mac)):
            if data is not None:
                archive.write_session_folder(
                    root, LABEL, data, render.RenderOptions(), "UTC", fallback_stem=session
                )
                for path in (root / LABEL).rglob("*"):
                    os.utime(path, (1_700_000_000, 1_700_000_000))

    def only_server(self, data: bytes, session: str) -> None:
        archive.write_session_folder(
            self.server, LABEL, data, render.RenderOptions(), "UTC", fallback_stem=session
        )

    def send(self, files: dict[str, bytes] | None = None) -> intake.Receipt:
        """The machine holds these files, and sends what is new."""
        for rel, data in (files or {}).items():
            self.write(self.home, rel, data)
        self.home.mkdir(parents=True, exist_ok=True)
        send.send(
            [send.Home(".claude", self.home)],
            self.place / "drop",
            self.top / "note",
            receipt=intake.receipt_bytes(self.place),
            full=True,
        )
        return intake.take(self.place)[-1]

    def beat(self, root: Path, start: datetime, **change: object) -> None:
        row: dict[str, object] = {
            "at": (start + timedelta(minutes=20)).isoformat(),
            "started_at": start.isoformat(),
            "ccw_version": "0.1.16",
            "failed": 0,
            "unfiled": 0,
            **change,
        }
        self.write(root, "_heartbeat.json", json.dumps(row).encode())

    def ready(
        self,
        day: int = 0,
        *,
        sent: bool = True,
        mac: dict[str, object] | None = None,
        server: dict[str, object] | None = None,
    ) -> None:
        """All of a night but the compare itself."""
        start = FIRST_NIGHT + timedelta(days=day)
        self.clock[0] = start + timedelta(minutes=30)
        if sent:
            self.send()
        self.beat(self.mac, start, **(mac or {}))
        self.beat(self.server, start + timedelta(hours=3), **(server or {}))

    def night(
        self,
        day: int = 0,
        *,
        sent: bool = True,
        mac: dict[str, object] | None = None,
        server: dict[str, object] | None = None,
        unpack: Callable[[Path], bytes] | None = None,
        other_homes: tuple[str, ...] = (),
    ) -> compare.Night:
        """One night: the Mac's sweep 2:00 to 2:20, a send at 2:30, the server's sweep
        at 5:00. Neither archive nor the machine's folder is touched by the compare."""
        self.ready(day, sent=sent, mac=mac, server=server)
        roots = (self.mac, self.server, self.place)
        before = [seen(root) for root in roots]
        try:
            return compare.night(
                self.mac,
                self.server,
                self.place,
                self.state,
                zone="UTC",
                unpack=unpack,
                other_homes=other_homes,
            )
        finally:
            assert [seen(root) for root in roots] == before


def seen(root: Path) -> dict[str, tuple[int, bytes]]:
    return {
        str(path): (path.lstat().st_mtime_ns, path.read_bytes())
        for path in sorted(root.rglob("*"))
        if path.is_file() and os.access(path, os.R_OK)
    }


@pytest.fixture()
def pair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Pair:
    clock = [FIRST_NIGHT]
    monkeypatch.setattr(send, "now", lambda: clock[0].timestamp())
    return Pair(tmp_path, clock)


def kinds(night: compare.Night) -> dict[str, int]:
    """The kinds that were counted; ccw's own heartbeat differs every night."""
    found = {kind: count for kind, count in night.counts.items() if count}
    found[compare.NOTES] = found.get(compare.NOTES, 0) - 1
    return {kind: count for kind, count in found.items() if count}


def harmless(night: compare.Night, **expected: int) -> None:
    assert night.unexplained == ()
    assert night.reasons == ()
    names = {
        "open": compare.OPEN,
        "owner": compare.OWNER,
        "more": compare.MORE,
        "notes": compare.NOTES,
        "memory": compare.MEMORY,
        "dates": compare.DATES,
        "replaced": compare.REPLACED,
        "spent": compare.SPENT,
        "real_name": compare.COPY_REAL_NAME,
        "unnamed": compare.COPY_UNNAMED,
        "packed": compare.COPY_PACKED,
        "twin": compare.TWIN,
        "other_home": compare.OTHER_HOME,
    }
    assert kinds(night) == {names[key]: count for key, count in expected.items()}


def unexplained(night: compare.Night, *expected: tuple[str, str, str]) -> None:
    assert [(one.name, one.file, one.why) for one in night.unexplained] == list(expected)
    assert [one.why for one in night.reasons] == [compare.UNEXPLAINED]
    assert not night.clean
    assert night.in_a_row == 0


MAIN = f"{UUID}.jsonl"
BASE = basic_session(session_id=UUID)


def test_two_equal_archives_are_a_clean_night(pair: Pair) -> None:
    night = pair.night()
    harmless(night)
    assert (night.clean, night.in_a_row, night.sessions) == (True, 1, 1)


# --- 1. still open ---------------------------------------------------------------------


def test_a_session_that_grew_after_the_macs_sweep_is_still_open(pair: Pair) -> None:
    grown = BASE + more("later")
    pair.session(BASE, grown)
    pair.send({f"{PROJECT}/{MAIN}": grown})
    harmless(pair.night(), open=1)


def test_a_session_the_mac_filed_after_the_send_is_still_open(pair: Pair) -> None:
    pair.session(BASE + more("later"), BASE)
    harmless(pair.night(), open=1)


def test_a_cut_last_line_is_set_aside(pair: Pair) -> None:
    grown = BASE + more("later")
    pair.session(BASE + b'{"type": "user", "mess', grown)
    pair.send({f"{PROJECT}/{MAIN}": grown})
    harmless(pair.night(), open=1)


def test_a_whole_last_line_without_its_end_is_a_line(pair: Pair) -> None:
    """Only the Mac has "mine": the line lacks its line end, not its last word."""
    grown = BASE + more("later")
    pair.session(BASE + more("mine").rstrip(b"\n"), grown)
    pair.send({f"{PROJECT}/{MAIN}": grown})
    unexplained(pair.night(), (FOLDER, MAIN, compare.BOTH_LACK))


def test_lines_only_the_server_has_need_a_list_even_at_the_end(pair: Pair) -> None:
    pair.session(BASE, BASE + more("planted"))
    unexplained(pair.night(), (FOLDER, MAIN, compare.NO_LIST))


def test_still_open_must_clear_by_the_next_night(pair: Pair) -> None:
    pair.session(BASE + more("later"), BASE)
    assert pair.night().in_a_row == 1
    unexplained(pair.night(1), (FOLDER, MAIN, compare.NOT_CLEARED))
    unexplained(pair.night(2), (FOLDER, MAIN, compare.NOT_CLEARED))


def test_a_copy_that_is_left_behind_is_not_excused_by_the_other_growing(pair: Pair) -> None:
    pair.session(BASE + more("later"), BASE)
    assert pair.night().clean
    pair.session(BASE + more("later") + more("and later"), BASE)
    unexplained(pair.night(1), (FOLDER, MAIN, compare.NOT_CLEARED))


def test_a_session_open_two_nights_that_moved_is_harmless(pair: Pair) -> None:
    one, two = BASE + more("one"), BASE + more("one") + more("two")
    pair.session(BASE, one)
    pair.send({f"{PROJECT}/{MAIN}": one})
    assert pair.night().clean
    pair.session(one, two)
    pair.send({f"{PROJECT}/{MAIN}": two})
    night = pair.night(1)
    harmless(night, open=1)
    assert night.in_a_row == 2


def test_an_empty_copy_is_not_the_start_of_anything(pair: Pair) -> None:
    (pair.server / FOLDER / MAIN).write_bytes(b"")
    night = pair.night()
    assert (FOLDER, MAIN, compare.SERVER_LACKS_LINES) in [
        (one.name, one.file, one.why) for one in night.unexplained
    ]


def test_a_sub_agent_can_be_still_open_too(pair: Pair) -> None:
    whole = subagent_session(AGENT, UUID)
    cut = whole[: whole.index(b"\n") + 1]
    pair.write(pair.mac, f"{AGENT_DIR}/{AGENT}.jsonl", whole)
    pair.write(pair.server, f"{AGENT_DIR}/{AGENT}.jsonl", cut)
    harmless(pair.night(), open=1)


def test_a_server_copy_that_lost_its_end_is_not_still_open(pair: Pair) -> None:
    """Both had the last line on the first night, and the Mac's file has not changed."""
    pair.session(BASE + more("later"))
    assert pair.night().clean
    archive_file = pair.server / FOLDER / MAIN
    archive_file.write_bytes(BASE)
    edit_manifest(pair, source_hash=store.sha256_hex(BASE))
    unexplained(pair.night(1), (FOLDER, MAIN, compare.LOST))
    unexplained(pair.night(1), (FOLDER, MAIN, compare.LOST))


def test_a_mac_copy_that_grew_since_the_last_night_is_still_open(pair: Pair) -> None:
    assert pair.night().clean
    pair.session(BASE + more("later"), BASE)
    late = (FIRST_NIGHT + timedelta(days=1)).timestamp()
    os.utime(pair.mac / FOLDER / MAIN, (late, late))
    harmless(pair.night(1), open=1)


# --- 2. account-owner lines ------------------------------------------------------------


def test_owner_lines_only_on_either_side_are_harmless(pair: Pair) -> None:
    head, tail = BASE.splitlines(keepends=True)
    pair.session(head + owner("one") + tail, BASE)
    harmless(pair.night(), owner=1)
    pair.session(basic_session(session_id=OTHER), session=OTHER)
    head, tail = basic_session(session_id=OTHER).splitlines(keepends=True)
    pair.write(pair.mac, f"{OTHER_FOLDER}/x", b"")  # keep the two folders apart
    pair.write(pair.server, f"{OTHER_FOLDER}/x", b"")
    pair.only_server(head + tail + owner("two"), OTHER)
    harmless(pair.night(1), owner=2)


def test_an_owner_line_at_the_end_never_has_to_clear(pair: Pair) -> None:
    pair.session(BASE, BASE + owner())
    harmless(pair.night(), owner=1)
    night = pair.night(1)
    harmless(night, owner=1)
    assert night.in_a_row == 2


def test_owner_lines_and_still_open_are_both_named(pair: Pair) -> None:
    head, tail = BASE.splitlines(keepends=True)
    grown = BASE + more("later")
    pair.session(head + owner() + tail, grown)
    pair.send({f"{PROJECT}/{MAIN}": grown})
    harmless(pair.night(), owner=1, open=1)


def test_a_line_that_only_looks_like_an_owner_line_is_conversation(pair: Pair) -> None:
    pair.session(BASE.replace(b"fix the flux", b"fix a session-owner flux"), BASE)
    unexplained(pair.night(), (FOLDER, MAIN, compare.BOTH_LACK))


# --- 3. the server has more ------------------------------------------------------------


def planted(pair: Pair) -> dict[str, bytes]:
    """A session on the server alone, with every kind of side file; returns the files
    of the machine it would have come from."""
    data = basic_session(session_id=OTHER)
    pair.only_server(data, OTHER)
    agent, tool, title = subagent_session(AGENT, OTHER), b"tool output", b'{"customTitle": "x"}'
    history = typed("hello", OTHER, "0123456789abcdef")
    side = f"{OTHER_FOLDER}/subagents/20260507-040000+0000_{AGENT}"
    for rel, body in {
        f"{side}/{AGENT}.jsonl": agent,
        f"{side}/meta.json": subagent_meta(),
        f"{OTHER_FOLDER}/tool-results/t.txt": tool,
        f"{OTHER_FOLDER}/file-history/abc@v1": b"old code",
        f"{OTHER_FOLDER}/pastes/0123456789abcdef.txt": b"pasted",
        f"{OTHER_FOLDER}/prompts.jsonl": history,
        f"{OTHER_FOLDER}/custom-title.json": title,
        f"{OTHER_FOLDER}/sidecars.json": b"{}",
    }.items():
        pair.write(pair.server, rel, body)
    pair.write(pair.server, f"{SNAPSHOTS}/x.jsonl", history)
    pair.write(pair.mac, f"{SNAPSHOTS}/x.jsonl", history)
    beside = f"{PROJECT}/{OTHER}"
    return {
        f"{beside}.jsonl": data + snapshot("/home/alice/widget/a.py", "abc@v1"),
        f"{beside}/subagents/agent-{AGENT}.jsonl": agent,
        f"{beside}/subagents/agent-{AGENT}.meta.json": subagent_meta(),
        f"{beside}/tool-results/t.txt": tool,
        f"{beside}/custom-title.json": title,
        f"file-history/{OTHER}/abc@v1": b"old code",
        "paste-cache/0123456789abcdef.txt": b"pasted",
        "history.jsonl": history,
    }


def test_a_whole_session_the_mac_missed_is_harmless_when_it_was_sent(pair: Pair) -> None:
    files = planted(pair)
    files[f"{PROJECT}/{OTHER}.jsonl"] = basic_session(session_id=OTHER)
    # The copy of a changed file needs a transcript that names it: this one's agent.
    files[f"{PROJECT}/{OTHER}.x.jsonl"] = b""
    pair.send({k: v for k, v in files.items() if not k.startswith("file-history")})
    (pair.server / OTHER_FOLDER / "file-history/abc@v1").rename(pair.top / "aside")
    night = pair.night()
    harmless(night, more=8)
    assert night.sessions == 2


def test_a_planted_session_is_unexplained_in_every_file(pair: Pair) -> None:
    planted(pair)
    night = pair.night()
    assert {one.why for one in night.unexplained} == {compare.NO_LIST}
    assert {one.name for one in night.unexplained} == {OTHER_FOLDER}
    assert len(night.unexplained) == 9
    assert OTHER_FOLDER in night.line()


def test_a_planted_file_beside_a_sent_session_is_unexplained(pair: Pair) -> None:
    files = planted(pair)
    pair.only_server(files[f"{PROJECT}/{OTHER}.jsonl"], OTHER)
    pair.send(files)
    pair.write(pair.server, f"{OTHER_FOLDER}/tool-results/planted.txt", b"planted")
    night = pair.night()
    assert (OTHER_FOLDER, "tool-results/planted.txt", compare.NO_LIST) in [
        (one.name, one.file, one.why) for one in night.unexplained
    ]


def test_bytes_sent_for_another_session_prove_nothing_here(pair: Pair) -> None:
    pair.send({f"{PROJECT}/{OTHER}/tool-results/t.txt": b"same words"})
    pair.write(pair.server, f"{FOLDER}/tool-results/t.txt", b"same words")
    unexplained(pair.night(), (FOLDER, "tool-results/t.txt", compare.NO_LIST))


def test_prompts_are_proved_by_the_history_they_were_cut_from(pair: Pair) -> None:
    pair.send({"history.jsonl": typed("hello") + typed("other", OTHER)})
    pair.write(pair.server, f"{FOLDER}/prompts.jsonl", typed("hello"))
    harmless(pair.night(), more=1)
    pair.write(pair.server, f"{FOLDER}/prompts.jsonl", typed("planted"))
    unexplained(pair.night(1), (FOLDER, "prompts.jsonl", compare.NO_LIST))


def test_a_line_the_mac_missed_is_harmless_when_it_was_sent(pair: Pair) -> None:
    head, tail = BASE.splitlines(keepends=True)
    whole = head + more("between") + tail
    pair.session(BASE, whole)
    pair.send({f"{PROJECT}/{MAIN}": whole})
    harmless(pair.night(), more=1)


def test_a_refused_file_is_not_on_a_confirmed_list(pair: Pair) -> None:
    """The list names the bytes, and the receipt says they are not held."""
    grown = BASE + more("later")
    pair.session(BASE, grown)
    pair.clock[0] = FIRST_NIGHT - timedelta(days=1)
    pair.write(pair.home, f"{PROJECT}/{MAIN}", grown)
    send.send(
        [send.Home(".claude", pair.home)], pair.place / "drop", pair.top / "note", receipt=None
    )
    (file,) = (pair.place / "drop").glob(f"batch-*/files/.claude/{PROJECT}/{MAIN}")
    file.write_bytes(b"damaged")
    assert not intake.take(pair.place)[-1].ok
    (pair.home / PROJECT / MAIN).rename(pair.top / "aside")
    unexplained(pair.night(), (FOLDER, MAIN, compare.NO_LIST))


def roll_receipts(pair: Pair) -> None:
    (pair.place / "receipt.json").write_bytes(b'{"receipts": []}')


def test_a_list_older_than_the_last_receipts_is_proved_by_the_kept_file(pair: Pair) -> None:
    grown = BASE + more("later")
    pair.session(BASE, grown)
    pair.clock[0] = FIRST_NIGHT - timedelta(days=9)
    pair.send({f"{PROJECT}/{MAIN}": grown})
    roll_receipts(pair)
    (pair.home / PROJECT / MAIN).rename(pair.top / "aside")
    harmless(pair.night(), open=1)
    (pair.place / f"keep/.claude/{PROJECT}/{MAIN}").write_bytes(BASE)
    pair.state.rename(pair.top / "old-state")
    roll_receipts(pair)
    unexplained(pair.night(1), (FOLDER, MAIN, compare.NO_LIST))


# --- 4. ccw's own notes ----------------------------------------------------------------


def test_ccws_own_notes_may_differ(pair: Pair) -> None:
    pair.write(pair.mac, "_catalog-backup.sqlite", b"one")
    pair.write(pair.server, "_catalog-backup.sqlite", b"two")
    pair.write(pair.mac, "_not-sessions/dirty-folders/2026-01-10/a.json", b"{}")
    pair.write(pair.server, f"{FOLDER}/origin.json", b"{}")
    harmless(pair.night(), notes=3)


def history(pair: Pair, root: Path, data: bytes) -> str:
    rel = f"{SNAPSHOTS}/{store.sha256_hex(data)[:12]}.jsonl"
    pair.write(root, rel, data)
    return rel


def test_older_dated_copies_of_the_prompt_history_may_differ(pair: Pair) -> None:
    one, two, three = typed("a"), typed("a") + typed("b"), typed("a") + typed("b") + typed("c")
    history(pair, pair.mac, one)
    history(pair, pair.server, two)
    history(pair, pair.mac, three)
    history(pair, pair.server, three)
    harmless(pair.night(), notes=2)


def test_the_newest_history_may_be_the_start_of_the_other(pair: Pair) -> None:
    one, two = typed("a"), typed("a") + typed("b")
    history(pair, pair.mac, one)
    history(pair, pair.server, two)
    pair.send({"history.jsonl": two})
    harmless(pair.night(), notes=2)
    rel = history(pair, pair.mac, one)
    unexplained(pair.night(1), (rel, "", compare.NOT_CLEARED))


def test_a_server_that_stays_behind_on_a_copy_both_hold_is_seen(pair: Pair) -> None:
    """The server's newest is one the Mac holds too, so only its age tells."""
    history(pair, pair.mac, typed("a") + typed("mine"))
    history(pair, pair.mac, typed("a"))
    old = history(pair, pair.server, typed("a"))
    harmless(pair.night(), notes=1)
    unexplained(pair.night(1), (old, "", compare.NOT_CLEARED))


def test_a_history_only_the_server_has_needs_a_list(pair: Pair) -> None:
    history(pair, pair.mac, typed("a"))
    planted = history(pair, pair.server, typed("a") + typed("planted"))
    unexplained(pair.night(), (planted, "", compare.NO_LIST))


def test_two_histories_that_went_apart_are_unexplained(pair: Pair) -> None:
    mine = history(pair, pair.mac, typed("a") + typed("mine"))
    theirs = history(pair, pair.server, typed("a") + typed("theirs"))
    pair.send({"history.jsonl": typed("a") + typed("theirs")})
    unexplained(
        pair.night(),
        (mine, "", compare.SERVER_LACKS_LINES),
        (theirs, "", compare.BOTH_LACK),
    )


# --- 5. project memory -----------------------------------------------------------------

MEMORY = f"{LABEL}/_memory/MEMORY.md"
SENT_MEMORY = f"{PROJECT}/memory/MEMORY.md"


def version(data: bytes) -> str:
    return f"{LABEL}/_memory-history/MEMORY.md/{store.sha256_hex(data)[:12]}.md"


def test_memory_that_changed_since_the_macs_sweep_is_harmless(pair: Pair) -> None:
    pair.write(pair.mac, MEMORY, b"old")
    pair.write(pair.mac, version(b"old"), b"old")
    pair.write(pair.server, MEMORY, b"new")
    pair.write(pair.server, version(b"new"), b"new")
    pair.send({SENT_MEMORY: b"new"})
    harmless(pair.night(), memory=3)


def test_memory_the_server_is_behind_on_is_unexplained(pair: Pair) -> None:
    """The last list says "new", and the server's archive still says "old"."""
    pair.clock[0] = FIRST_NIGHT - timedelta(days=1)
    pair.send({SENT_MEMORY: b"old", "projects/-home-alice-gadget/memory/MEMORY.md": b"old"})
    pair.clock[0] = FIRST_NIGHT
    pair.send({SENT_MEMORY: b"new"})
    pair.write(pair.mac, MEMORY, b"new")
    pair.write(pair.server, MEMORY, b"old")
    unexplained(pair.night(), (MEMORY, "", compare.DIFFERS))


def test_memory_neither_side_got_from_the_last_send_is_unexplained(pair: Pair) -> None:
    pair.write(pair.mac, MEMORY, b"old")
    pair.write(pair.server, MEMORY, b"planted")
    pair.send({SENT_MEMORY: b"new"})
    unexplained(pair.night(), (MEMORY, "", compare.DIFFERS))


def test_memory_of_another_source_of_the_label_proves_nothing(pair: Pair) -> None:
    rel = f"{LABEL}/_memory/_from--home-alice-gadget/MEMORY.md"
    pair.send({SENT_MEMORY: b"same words"})
    pair.write(pair.server, rel, b"same words")
    unexplained(pair.night(), (rel, "", compare.NO_LIST))
    pair.send({"projects/-home-alice-gadget/memory/MEMORY.md": b"same words"})
    harmless(pair.night(1), more=1)


def test_a_memory_version_only_the_server_has_needs_a_list(pair: Pair) -> None:
    pair.write(pair.server, version(b"planted"), b"planted")
    unexplained(pair.night(), (version(b"planted"), "", compare.NO_LIST))


def test_memory_that_was_never_sent_is_not_called_older(pair: Pair) -> None:
    """The Mac's sweep read "newest", and the file was gone before the send."""
    pair.clock[0] = FIRST_NIGHT - timedelta(days=1)
    pair.send({SENT_MEMORY: b"old"})
    (pair.home / SENT_MEMORY).rename(pair.top / "aside")
    pair.write(pair.mac, MEMORY, b"newest")
    pair.write(pair.server, MEMORY, b"old")
    for day in range(2):
        unexplained(pair.night(day), (MEMORY, "", compare.DIFFERS))


def test_a_memory_file_the_server_lacks_is_unexplained(pair: Pair) -> None:
    pair.write(pair.mac, MEMORY, b"new")
    unexplained(pair.night(), (MEMORY, "", compare.SERVER_LACKS))


def test_a_memory_version_the_server_lost_is_unexplained_for_good(pair: Pair) -> None:
    pair.both(version(b"old"), b"old")
    assert pair.night().clean
    (pair.server / version(b"old")).rename(pair.top / "aside")
    unexplained(pair.night(1), (version(b"old"), "", compare.LOST))
    unexplained(pair.night(2), (version(b"old"), "", compare.LOST))


# --- 6. file dates ---------------------------------------------------------------------


def test_the_same_bytes_with_another_date(pair: Pair) -> None:
    os.utime(pair.server / FOLDER / MAIN, (1, 1))
    harmless(pair.night(), dates=1)


# --- 7. copies of files Claude changed -------------------------------------------------


def copies(pair: Pair, *names: str) -> None:
    for name in names:
        pair.write(pair.mac, f"{FOLDER}/file-history/{name}", b"old code")


def test_each_reason_a_copy_was_not_sent_has_its_own_count(pair: Pair) -> None:
    copies(pair, "env@v1", "lost@v1", "lost@v2")
    named = BASE + snapshot("/home/alice/widget/.env", "env@v1")
    pair.session(named)
    pair.send({f"{PROJECT}/{MAIN}": named})
    harmless(pair.night(), real_name=1, unnamed=2)


def test_a_copy_of_a_packed_session_is_counted_as_packed(pair: Pair) -> None:
    copies(pair, "abc@v1")
    pair.send({f"{PROJECT}/{MAIN}.zst": b"packed"})
    harmless(pair.night(), packed=1)


def test_a_copy_its_archived_transcript_names_is_not_called_unnamed(pair: Pair) -> None:
    """The session left the machine before its transcript was ever sent."""
    copies(pair, "abc@v1", "lost@v1")
    pair.session(BASE + snapshot("/home/alice/widget/a.py", "abc@v1"))
    pair.send({f"{PROJECT}/{OTHER}.jsonl": basic_session(session_id=OTHER)})
    pair.session(basic_session(session_id=OTHER), session=OTHER)
    night = pair.night()
    unexplained(night, (FOLDER, "file-history/abc@v1", compare.SERVER_LACKS))
    assert night.counts[compare.COPY_UNNAMED] == 1


def test_a_copy_of_a_session_packed_after_it_was_sent(pair: Pair) -> None:
    """The plain transcript still names the file, and by now the machine cannot ask it."""
    copies(pair, "abc@v1")
    named = BASE + snapshot("/home/alice/widget/a.py", "abc@v1")
    pair.session(named)
    pair.send({f"{PROJECT}/{MAIN}": named, f"{PROJECT}/{MAIN}.zst": zlib.compress(named)})
    harmless(pair.night(unpack=squeeze), packed=1, twin=1)


def test_a_copy_that_should_have_been_sent_is_unexplained(pair: Pair) -> None:
    copies(pair, "abc@v1")
    named = BASE + snapshot("/home/alice/widget/a.py", "abc@v1")
    pair.session(named)
    pair.send({f"{PROJECT}/{MAIN}": named})
    unexplained(pair.night(), (FOLDER, "file-history/abc@v1", compare.SERVER_LACKS))


def test_a_copy_that_was_sent_and_never_filed_is_unexplained(pair: Pair) -> None:
    copies(pair, "abc@v1")
    named = BASE + snapshot("/home/alice/widget/a.py", "abc@v1")
    pair.session(named)
    pair.clock[0] = FIRST_NIGHT + timedelta(minutes=30)
    pair.send({f"{PROJECT}/{MAIN}": named, f"file-history/{UUID}/abc@v1": b"old code"})
    pair.write(pair.place, f"keep/.claude/{PROJECT}/{MAIN}", BASE)  # it names nothing now
    unexplained(pair.night(sent=False), (FOLDER, "file-history/abc@v1", compare.SERVER_LACKS))


def test_a_second_version_of_a_copy_is_asked_about_by_its_own_name(pair: Pair) -> None:
    mark = store.sha256_hex(b"old code")[:12]
    copies(pair, f"abc@v1.{mark}")
    named = BASE + snapshot("/home/alice/widget/a.py", "abc@v1")
    pair.session(named)
    pair.send({f"{PROJECT}/{MAIN}": named})
    unexplained(pair.night(), (FOLDER, f"file-history/abc@v1.{mark}", compare.SERVER_LACKS))


def test_a_copy_the_server_lost_is_never_called_not_sent(pair: Pair) -> None:
    pair.both(f"{FOLDER}/file-history/abc@v1", b"old code")
    pair.send({f"{PROJECT}/{MAIN}.zst": b"packed"})
    assert pair.night().clean
    (pair.server / FOLDER / "file-history/abc@v1").rename(pair.top / "aside")
    unexplained(pair.night(1), (FOLDER, "file-history/abc@v1", compare.LOST))


def test_a_stranded_copy_has_its_reason_too(pair: Pair) -> None:
    rel = f"_not-sessions/stranded-file-history/{OTHER}/abc@v1"
    pair.write(pair.mac, rel, b"old code")
    pair.send({f"{PROJECT}/{OTHER}.jsonl.zst": b"packed"})
    harmless(pair.night(), packed=1)


# --- 8. a packed file beside its plain twin --------------------------------------------


def twins(pair: Pair, plain: bytes, packed: bytes) -> None:
    pair.send({f"{PROJECT}/{MAIN}": plain, f"{PROJECT}/{MAIN}.zst": zlib.compress(packed)})


KEPT_TWIN = f"keep/.claude/{PROJECT}/{MAIN}.zst"


@pytest.mark.parametrize("packed", [BASE, BASE + more("later"), owner() + BASE])
def test_a_packed_file_that_says_the_same_is_harmless(pair: Pair, packed: bytes) -> None:
    twins(pair, BASE, packed)
    harmless(pair.night(unpack=squeeze), twin=1)


def test_a_packed_file_that_says_something_else_is_unexplained(pair: Pair) -> None:
    twins(pair, BASE + more("plain"), BASE + more("packed"))
    unexplained(pair.night(unpack=squeeze), (KEPT_TWIN, "", compare.PACKED_DIFFERS))


@pytest.mark.parametrize("unpack", [None, squeeze])
def test_a_packed_file_nothing_can_read_is_unexplained(
    pair: Pair, unpack: Callable[[Path], bytes] | None
) -> None:
    pair.send({f"{PROJECT}/{MAIN}": BASE, f"{PROJECT}/{MAIN}.zst": b"not packed at all"})
    unexplained(pair.night(unpack=unpack), (KEPT_TWIN, "", compare.PACKED_UNREAD))


def test_a_packed_twin_inside_an_archive(pair: Pair) -> None:
    pair.write(pair.server, f"{FOLDER}/{MAIN}.zst", zlib.compress(BASE))
    harmless(pair.night(unpack=squeeze), twin=1)


@pytest.mark.parametrize("side", ["mac", "server"])
def test_a_packed_file_of_one_side_that_holds_more_is_unexplained(pair: Pair, side: str) -> None:
    root = pair.mac if side == "mac" else pair.server
    pair.write(root, f"{FOLDER}/{MAIN}.zst", zlib.compress(BASE + more("only here")))
    unexplained(pair.night(unpack=squeeze), (FOLDER, f"{MAIN}.zst", compare.PACKED_DIFFERS))


def test_a_packed_file_of_the_macs_that_the_servers_plain_copy_holds(pair: Pair) -> None:
    grown = BASE + more("later")
    pair.session(BASE, grown)
    pair.write(pair.mac, f"{FOLDER}/{MAIN}.zst", zlib.compress(grown))
    pair.send({f"{PROJECT}/{MAIN}": grown})
    harmless(pair.night(unpack=squeeze), open=1, twin=1)


def test_a_packed_file_of_the_servers_that_was_sent(pair: Pair) -> None:
    packed = zlib.compress(BASE + more("later"))
    pair.write(pair.server, f"{FOLDER}/{MAIN}.zst", packed)
    pair.send({f"{PROJECT}/{MAIN}.zst": packed})
    harmless(pair.night(unpack=squeeze), twin=1)


def test_a_reader_with_errors_of_its_own_does_not_stop_the_night(pair: Pair) -> None:
    class OwnError(Exception):
        pass

    def broken(path: Path) -> bytes:
        raise OwnError(path)

    twins(pair, BASE, BASE)
    unexplained(pair.night(unpack=broken), (KEPT_TWIN, "", compare.PACKED_UNREAD))


# --- 9. a home that is not sent --------------------------------------------------------


def test_a_session_of_a_home_not_sent_is_counted_apart(pair: Pair) -> None:
    pair.write(pair.mac, f"{OTHER_FOLDER}/{OTHER}.jsonl", basic_session(session_id=OTHER))
    harmless(pair.night(other_homes=(OTHER,)), other_home=1)
    unexplained(pair.night(1), (OTHER_FOLDER, f"{OTHER}.jsonl", compare.SERVER_LACKS))


def test_a_session_of_a_home_not_sent_that_the_server_lost(pair: Pair) -> None:
    pair.session(basic_session(session_id=OTHER), session=OTHER)
    assert pair.night().clean
    (pair.server / OTHER_FOLDER).rename(pair.top / "aside")
    night = pair.night(1, other_homes=(OTHER,))
    unexplained(night, (OTHER_FOLDER, f"{OTHER}.jsonl", compare.LOST))


# --- never harmless --------------------------------------------------------------------


@pytest.mark.parametrize(
    "rel",
    [
        f"{AGENT_DIR}/{AGENT}.jsonl",
        f"{AGENT_DIR}/meta.json",
        f"{FOLDER}/tool-results/pdf-1/page-01.jpg",
        f"{FOLDER}/todos/{UUID}-agent-{UUID}.json",
        f"{FOLDER}/pastes/0123456789abcdef.txt",
        f"{FOLDER}/prompts.jsonl",
        f"{FOLDER}/custom-title.json",
        f"{FOLDER}/model-calls/calls.jsonl.record",
        f"{FOLDER}/brand-new.bin",
    ],
)
def test_a_side_file_the_server_lacks_or_changed_is_unexplained(pair: Pair, rel: str) -> None:
    file = rel.removeprefix(f"{FOLDER}/")
    pair.write(pair.mac, rel, b"one\nmine\n")
    unexplained(pair.night(), (FOLDER, file, compare.SERVER_LACKS))
    pair.write(pair.server, rel, b"one\ntheirs\n")
    (found,) = pair.night(1).unexplained
    assert (found.name, found.file) == (FOLDER, file)


@pytest.mark.parametrize(
    "rel",
    [
        f"{LABEL}/project.json",
        "_not-sessions/journals/wf.jsonl",
        "_not-sessions/imported/0123456789ab_x.jsonl",
        f"_not-sessions/stranded-sidecars/{OTHER}/tool-results/t.txt",
        f"_orphaned-subagents/{LABEL}/20260507-040000+0000_{AGENT}/{AGENT}.jsonl",
        "a-stray-file.txt",
        "gadget/a-stray-file.txt",
    ],
)
def test_every_file_outside_a_session_is_compared_too(pair: Pair, rel: str) -> None:
    pair.write(pair.mac, rel, b"one\nmine\n")
    unexplained(pair.night(), (rel, "", compare.SERVER_LACKS))
    pair.write(pair.server, rel, b"one\ntheirs\n")
    (found,) = pair.night(1).unexplained
    assert found.name == rel
    (pair.mac / rel).rename(pair.top / "aside")
    unexplained(pair.night(2), (rel, "", compare.NO_LIST))


def test_an_orphaned_agent_the_mac_missed_brings_its_note(pair: Pair) -> None:
    folder = f"_orphaned-subagents/{LABEL}/20260507-040000+0000_{AGENT}"
    data = subagent_session(AGENT, OTHER)
    pair.write(pair.server, f"{folder}/{AGENT}.jsonl", data)
    pair.write(pair.server, f"{folder}/orphan.json", b"{}")
    pair.write(pair.server, f"{folder}/meta.json", subagent_meta())
    beside = f"{PROJECT}/{OTHER}/subagents/agent-{AGENT}"
    pair.send({f"{beside}.jsonl": data, f"{beside}.meta.json": subagent_meta()})
    harmless(pair.night(), more=3)


def test_two_copies_that_each_hold_a_line_are_unexplained(pair: Pair) -> None:
    pair.session(BASE + more("mine"), BASE + more("theirs"))
    pair.send({f"{PROJECT}/{MAIN}": BASE + more("theirs")})
    unexplained(pair.night(), (FOLDER, MAIN, compare.BOTH_LACK))


def test_a_line_in_the_middle_the_server_lacks_is_unexplained(pair: Pair) -> None:
    head, tail = BASE.splitlines(keepends=True)
    pair.session(head + more("between") + tail, BASE)
    unexplained(pair.night(), (FOLDER, MAIN, compare.SERVER_LACKS_LINES))


def test_a_session_under_another_project_on_the_server_says_so(pair: Pair) -> None:
    (pair.server / FOLDER).rename(pair.server / "moved")
    (pair.server / "gadget").mkdir()
    (pair.server / "moved").rename(pair.server / FOLDER.replace(LABEL, "gadget"))
    night = pair.night()
    assert {(one.name, one.why) for one in night.unexplained} == {
        (FOLDER, compare.ELSEWHERE),
        (FOLDER.replace(LABEL, "gadget"), compare.ELSEWHERE),
    }


def test_a_session_under_two_projects_on_both_sides_is_compared_twice(pair: Pair) -> None:
    for root in (pair.mac, pair.server):
        archive.write_session_folder(
            root, "gadget", BASE, render.RenderOptions(), "UTC", fallback_stem=UUID
        )
    assert pair.night().sessions == 2


def test_a_clash_the_intake_kept_is_unexplained(pair: Pair) -> None:
    pair.send({f"{PROJECT}/{MAIN}": BASE + more("one")})
    pair.send({f"{PROJECT}/{MAIN}": BASE + more("two")})
    night = pair.night()
    assert [one.why for one in night.unexplained] == [compare.CLASH]


def test_a_root_marker_that_differs_is_unexplained(pair: Pair) -> None:
    marker = json.loads((pair.server / MARKER).read_bytes())
    pair.write(pair.server, MARKER, json.dumps({**marker, "created": "2026-01-01"}).encode())
    unexplained(pair.night(), (MARKER, "", compare.DIFFERS))


# --- pages -----------------------------------------------------------------------------


def test_pages_are_never_read(pair: Pair) -> None:
    (pair.server / FOLDER / "transcript.md").write_bytes(b"other words")
    harmless(pair.night())


def edit_manifest(pair: Pair, **change: object) -> None:
    path = pair.server / FOLDER / "manifest.json"
    path.write_text(json.dumps({**json.loads(path.read_bytes()), **change}))


@pytest.mark.parametrize(
    "change", [{"config": {}}, {"renderer_version": "9"}, {"source_hash": "0" * 64}]
)
def test_pages_drawn_from_or_with_something_else_are_unexplained(
    pair: Pair, change: dict[str, object]
) -> None:
    edit_manifest(pair, **change)
    unexplained(pair.night(), (FOLDER, "pages", compare.PAGES_DIFFER))


@pytest.mark.parametrize("name", ["transcript.md", "manifest.json"])
def test_missing_pages_are_unexplained(pair: Pair, name: str) -> None:
    (pair.server / FOLDER / name).rename(pair.top / "aside")
    unexplained(pair.night(), (FOLDER, "pages", compare.PAGES_DIFFER))


def test_pages_missing_beside_a_whole_session_are_not_still_open(pair: Pair) -> None:
    """No pages, a shorter transcript, and a conversation that should have had them."""
    grown = BASE + more("later")
    pair.session(BASE, grown)
    pair.send({f"{PROJECT}/{MAIN}": grown})
    for name in ("manifest.json", *archive.GENERATED_NAMES):
        path = pair.mac / FOLDER / name
        if path.exists():
            path.rename(pair.top / f"aside-{name}")
    unexplained(pair.night(), (FOLDER, "pages", compare.PAGES_DIFFER))


@pytest.mark.parametrize("side", ["mac", "server"])
def test_a_folder_of_pages_alone_is_unexplained(pair: Pair, side: str) -> None:
    pair.session(basic_session(session_id=OTHER), session=OTHER)
    for root in (pair.mac, pair.server):
        path = root / OTHER_FOLDER / f"{OTHER}.jsonl"
        path.rename(pair.top / f"aside-{root.name}")
    gone = pair.server if side == "mac" else pair.mac
    (gone / OTHER_FOLDER).rename(pair.top / "aside")
    unexplained(pair.night(), (OTHER_FOLDER, "pages", compare.PAGES_DIFFER))


def test_a_planted_page_of_a_sub_agent_is_unexplained(pair: Pair) -> None:
    pair.write(pair.server, f"{AGENT_DIR}/conversation.html", b"planted")
    unexplained(pair.night(), (FOLDER, "pages", compare.PAGES_DIFFER))


@pytest.mark.parametrize("change", ["manifest.json", "transcript.md", "hash"])
def test_the_pages_of_a_session_only_the_server_has_are_checked(pair: Pair, change: str) -> None:
    data = basic_session(session_id=OTHER)
    pair.only_server(data, OTHER)
    pair.send({f"{PROJECT}/{OTHER}.jsonl": data})
    folder = pair.server / OTHER_FOLDER
    if change == "hash":
        row = json.loads((folder / "manifest.json").read_bytes())
        (folder / "manifest.json").write_text(json.dumps({**row, "source_hash": "0" * 64}))
    else:
        (folder / change).rename(pair.top / "aside")
    unexplained(pair.night(), (OTHER_FOLDER, "pages", compare.PAGES_DIFFER))


def test_a_copy_too_short_to_have_pages_is_still_open(pair: Pair) -> None:
    """A session with no conversation yet has no pages, by design."""
    start = jsonl(
        {"type": "system", "sessionId": OTHER, "timestamp": "2026-01-05T10:00:00.000Z"}
    )
    whole = start + basic_session(session_id=OTHER)
    archive.write_session_folder(
        pair.mac, LABEL, start, render.RenderOptions(), "UTC", fallback_stem=OTHER
    )
    assert not (pair.mac / OTHER_FOLDER / "manifest.json").exists()
    pair.only_server(whole, OTHER)
    pair.send({f"{PROJECT}/{OTHER}.jsonl": whole})
    night = pair.night()
    assert night.unexplained == ()
    assert kinds(night)[compare.OPEN] == 1


# --- what is left out ------------------------------------------------------------------


def test_finder_files_and_half_written_ones_are_left_out_and_counted(pair: Pair) -> None:
    pair.write(pair.mac, f"{FOLDER}/.DS_Store", b"x")
    pair.write(pair.mac, f"{LABEL}/.DS_Store", b"x")
    pair.write(pair.server, f"{FOLDER}/.a.jsonl.abcdefgh.tmp", b"x")
    night = pair.night()
    harmless(night)
    assert night.left_out == 3
    assert "left out 3" in night.line()


# --- the four expected groups: unexplained, and counted apart --------------------------


def test_a_side_file_caught_at_two_moments_has_its_own_word(pair: Pair) -> None:
    """Each side keeps every version it happened to see, for ever."""
    rel = f"{FOLDER}/tool-results/t.txt"
    late = f"{FOLDER}/tool-results/t.{store.sha256_hex(b'whole')[:12]}.txt"
    pair.write(pair.mac, rel, b"half")
    pair.write(pair.mac, late, b"whole")
    pair.write(pair.server, rel, b"whole")
    night = pair.night()
    unexplained(
        night,
        (FOLDER, late.removeprefix(f"{FOLDER}/"), compare.TWO_MOMENTS),
        (FOLDER, "tool-results/t.txt", compare.TWO_MOMENTS),
    )
    assert f"of them {compare.TWO_MOMENTS} 2" in night.line()


@pytest.mark.parametrize("name", ["custom-title.json", "precompact.json", "sidecars.json"])
def test_a_file_rewritten_between_the_sweeps_has_its_own_word(pair: Pair, name: str) -> None:
    pair.write(pair.mac, f"{FOLDER}/{name}", b"{}")
    pair.write(pair.server, f"{FOLDER}/{name}", b"[]")
    unexplained(pair.night(), (FOLDER, name, compare.REWRITTEN))


def test_a_project_file_that_differs_has_its_own_word(pair: Pair) -> None:
    pair.write(pair.mac, f"{LABEL}/project.json", b"{}")
    pair.write(pair.server, f"{LABEL}/project.json", b"[]")
    unexplained(pair.night(), (f"{LABEL}/project.json", "", compare.REWRITTEN))


def test_a_side_file_the_mac_filed_after_the_send_has_its_own_word(pair: Pair) -> None:
    path = pair.write(pair.mac, f"{FOLDER}/tool-results/t.txt", b"x")
    late = (FIRST_NIGHT + timedelta(hours=2)).timestamp()
    os.utime(path, (late, late))
    unexplained(pair.night(), (FOLDER, "tool-results/t.txt", compare.AFTER_SEND))


def test_memory_in_the_other_folder_of_its_project_has_its_own_word(pair: Pair) -> None:
    mac, server = f"{LABEL}/_memory/M.md", f"{LABEL}/_memory/_from--home-alice-b/M.md"
    pair.write(pair.mac, mac, b"notes")
    pair.write(pair.server, server, b"notes")
    unexplained(
        pair.night(), (mac, "", compare.SHARED_MEMORY), (server, "", compare.SHARED_MEMORY)
    )


# --- files written over between the two sweeps (the first real night, 2027-01-02) -------

SIDE = f"{PROJECT}/{UUID}"
BOUNDARY = "compact_boundary"
POINT = "cccccccc-1111-4111-8111-cccccccccccc"
# The line a draft is made at.
TALK = BASE + jsonl(
    entry("user", "go on", "2026-01-05T10:30:00.000Z", session_id=UUID, uuid=POINT)
)


def draft(hour: int, session: str = UUID) -> bytes:
    """A compaction Claude Code worked out ahead of time, as it writes it."""
    at = f"2026-01-10T{hour:02}:00:00.000Z"
    row = {"version": 7, "sessionId": session, "createdAt": at, "precomputedAtUuid": POINT}
    return json.dumps(row).encode()


def compaction(hour: int, subtype: str = BOUNDARY, session: str = UUID) -> bytes:
    at = f"2026-01-10T{hour:02}:00:00.000Z"
    row = {"type": "system", "subtype": subtype, "timestamp": at, "sessionId": session}
    return json.dumps(row).encode() + b"\n"


def keep_draft(pair: Pair, root: Path, data: bytes, *, latest: bool = True) -> str:
    """One draft as a sweep files it. Returns its dated twin's name in the folder."""
    twin = f"precompact-history/{store.sha256_hex(data)[:12]}.json"
    pair.write(root, f"{FOLDER}/{twin}", data)
    if latest:
        pair.write(root, f"{FOLDER}/precompact.json", data)
    return twin


def test_a_title_changed_since_the_macs_sweep_is_harmless(pair: Pair) -> None:
    pair.write(pair.mac, f"{FOLDER}/custom-title.json", b'{"customTitle": "old"}')
    new = b'{"customTitle": "new"}'
    pair.write(pair.server, f"{FOLDER}/custom-title.json", new)
    pair.ready()
    pair.send({f"{SIDE}/custom-title.json": new})
    harmless(pair.night(sent=False), replaced=1)


def test_a_title_the_server_is_behind_on_is_unexplained(pair: Pair) -> None:
    old, new = b'{"customTitle": "old"}', b'{"customTitle": "new"}'
    pair.write(pair.mac, f"{FOLDER}/custom-title.json", new)
    pair.write(pair.server, f"{FOLDER}/custom-title.json", old)
    pair.ready()
    pair.send({f"{SIDE}/custom-title.json": old})
    pair.clock[0] += timedelta(minutes=5)
    pair.send({f"{SIDE}/custom-title.json": new})
    unexplained(pair.night(sent=False), (FOLDER, "custom-title.json", compare.REWRITTEN))


def test_a_title_sent_before_the_macs_sweep_proves_nothing(pair: Pair) -> None:
    old = b'{"customTitle": "old"}'
    pair.write(pair.mac, f"{FOLDER}/custom-title.json", b'{"customTitle": "new"}')
    pair.write(pair.server, f"{FOLDER}/custom-title.json", old)
    pair.clock[0] = FIRST_NIGHT - timedelta(hours=3)
    pair.send({f"{SIDE}/custom-title.json": old})
    (pair.home / SIDE / "custom-title.json").rename(pair.top / "moved-away.json")
    unexplained(pair.night(), (FOLDER, "custom-title.json", compare.REWRITTEN))


def test_a_title_of_another_session_proves_nothing(pair: Pair) -> None:
    new = b'{"customTitle": "new"}'
    pair.write(pair.mac, f"{FOLDER}/custom-title.json", b'{"customTitle": "old"}')
    pair.write(pair.server, f"{FOLDER}/custom-title.json", new)
    pair.ready()
    pair.send({f"{PROJECT}/{OTHER}/custom-title.json": new})
    unexplained(pair.night(sent=False), (FOLDER, "custom-title.json", compare.REWRITTEN))


def test_a_version_sent_after_the_servers_sweep_changes_nothing(pair: Pair) -> None:
    """A session that goes on renames again before the compare runs."""
    new = b'{"customTitle": "new"}'
    pair.write(pair.mac, f"{FOLDER}/custom-title.json", b'{"customTitle": "old"}')
    pair.write(pair.server, f"{FOLDER}/custom-title.json", new)
    pair.ready()
    pair.send({f"{SIDE}/custom-title.json": new})
    pair.clock[0] += timedelta(hours=4)
    pair.send({f"{SIDE}/custom-title.json": b'{"customTitle": "newest"}'})
    harmless(pair.night(sent=False), replaced=1)


def test_a_sub_agents_note_written_over_is_harmless_too(pair: Pair) -> None:
    agent = subagent_session(AGENT, UUID)
    pair.both(f"{AGENT_DIR}/{AGENT}.jsonl", agent)
    pair.write(pair.mac, f"{AGENT_DIR}/meta.json", b'{"description": "a"}')
    new = b'{"description": "b"}'
    pair.write(pair.server, f"{AGENT_DIR}/meta.json", new)
    pair.ready()
    pair.send({f"{SIDE}/subagents/agent-{AGENT}.meta.json": new})
    harmless(pair.night(sent=False), replaced=1)


def test_a_draft_replaced_by_a_later_one_is_harmless(pair: Pair) -> None:
    """What the first night had: the Mac's draft and its dated twin, the server's own."""
    keep_draft(pair, pair.mac, draft(1))
    keep_draft(pair, pair.server, draft(4))
    pair.ready()
    pair.send({f"{SIDE}/precompact.json": draft(4)})
    harmless(pair.night(sent=False), replaced=1, spent=1, more=1)


def test_a_later_draft_that_was_never_sent_excuses_nothing(pair: Pair) -> None:
    mac = keep_draft(pair, pair.mac, draft(1))
    server = keep_draft(pair, pair.server, draft(4))
    night = pair.night()
    assert {(one.file, one.why) for one in night.unexplained} == {
        (mac, compare.REWRITTEN),
        (server, compare.NO_LIST),
        ("precompact.json", compare.REWRITTEN),
    }


def test_an_earlier_draft_does_not_excuse_a_later_one(pair: Pair) -> None:
    mac = keep_draft(pair, pair.mac, draft(4))
    keep_draft(pair, pair.server, draft(1))
    pair.clock[0] = FIRST_NIGHT - timedelta(hours=3)
    pair.send({f"{SIDE}/precompact.json": draft(1)})
    (pair.home / SIDE / "precompact.json").rename(pair.top / "moved-away.json")
    unexplained(
        pair.night(),
        (FOLDER, mac, compare.REWRITTEN),
        (FOLDER, "precompact.json", compare.REWRITTEN),
    )


def test_a_draft_that_was_used_before_the_send_is_harmless(pair: Pair) -> None:
    """Claude Code removes a draft once it is used, so the server never sees it."""
    whole = TALK + compaction(4)
    pair.session(TALK, whole)
    keep_draft(pair, pair.mac, draft(1))
    pair.ready()
    pair.send({f"{PROJECT}/{MAIN}": whole})
    harmless(pair.night(sent=False), open=1, spent=2)


def test_a_used_draft_beside_an_older_one_both_hold_is_harmless(pair: Pair) -> None:
    whole = TALK + compaction(4)
    pair.session(TALK, whole)
    keep_draft(pair, pair.mac, draft(0), latest=False)
    keep_draft(pair, pair.server, draft(0))
    keep_draft(pair, pair.mac, draft(1))
    pair.ready()
    pair.send({f"{PROJECT}/{MAIN}": whole})
    harmless(pair.night(sent=False), open=1, replaced=1, spent=1)


@pytest.mark.parametrize(
    "talk",
    [
        TALK,
        TALK + compaction(0),
        TALK + compaction(4, "turn_duration"),
        TALK + compaction(4, session=OTHER),  # came in from a session this one goes on from
        BASE + compaction(4) + TALK.removeprefix(BASE),  # stands before the draft's line
        BASE + compaction(4),  # the draft's line is not here at all
    ],
)
def test_a_draft_nothing_came_after_is_unexplained(pair: Pair, talk: bytes) -> None:
    pair.session(talk)
    twin = keep_draft(pair, pair.mac, draft(1))
    unexplained(
        pair.night(),
        (FOLDER, twin, compare.REWRITTEN),
        (FOLDER, "precompact.json", compare.REWRITTEN),
    )


@pytest.mark.parametrize("data", [draft(1, OTHER), b"[]", b"{", b'{"createdAt": 1}'])
def test_only_a_draft_of_this_session_can_be_spent(pair: Pair, data: bytes) -> None:
    pair.session(TALK + compaction(4))
    twin = keep_draft(pair, pair.mac, data, latest=False)
    unexplained(pair.night(), (FOLDER, twin, compare.REWRITTEN))


@pytest.mark.parametrize("sent", [True, False])
@pytest.mark.parametrize("mac", [TALK + more("mine"), TALK + compaction(4) + more("mine")])
def test_no_draft_is_excused_when_the_server_has_another_text(
    pair: Pair, mac: bytes, sent: bool
) -> None:
    """The Mac's transcript holds a line the server lacks: not one session going on."""
    whole = TALK + compaction(4)
    pair.session(mac, whole)
    twin = keep_draft(pair, pair.mac, draft(1), latest=not sent)
    files = {f"{PROJECT}/{MAIN}": whole}
    if sent:
        keep_draft(pair, pair.server, draft(4))
        files[f"{SIDE}/precompact.json"] = draft(4)
    pair.ready()
    pair.send(files)
    night = pair.night(sent=False)
    assert (FOLDER, twin) in {(one.name, one.file) for one in night.unexplained}
    assert night.counts.get(compare.SPENT, 0) == 0


def test_a_draft_the_server_lost_is_unexplained(pair: Pair) -> None:
    pair.session(TALK + compaction(4))
    twin = keep_draft(pair, pair.mac, draft(1), latest=False)
    keep_draft(pair, pair.server, draft(1), latest=False)
    harmless(pair.night())
    (pair.server / FOLDER / twin).rename(pair.top / "moved-away.json")
    unexplained(pair.night(1), (FOLDER, twin, compare.LOST))


# --- the line test, read from disk -----------------------------------------------------

A, B, C = more("a"), more("b"), more("c")


@pytest.mark.parametrize("part", [b"", A, A + B, A + C, B + A, A + A, A + B[:30], B[:30]])
@pytest.mark.parametrize("whole", [b"", A, A + B, A + B + C, owner() + A + b"\n" + B, A + A])
def test_the_line_test_is_the_shared_one(tmp_path: Path, whole: bytes, part: bytes) -> None:
    (tmp_path / "whole").write_bytes(whole)
    (tmp_path / "part").write_bytes(part)
    found = compare._has_every_line(  # pyright: ignore[reportPrivateUsage]
        tmp_path / "whole", tmp_path / "part"
    )
    assert found == has_every_line(whole, part)
