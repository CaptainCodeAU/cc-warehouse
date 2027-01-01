"""Oracle tests: when a night is clean, how clean nights are counted, and what the
night's lines say (#11540, stage 2)."""

import json
import os
from datetime import timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from test_compare_kinds import (
    BASE,
    FIRST_NIGHT,
    FOLDER,
    LABEL,
    MAIN,
    OTHER,
    PROJECT,
    UUID,
    Pair,
    kinds,
    more,
)
from test_compare_kinds import pair as pair  # the fixture
from test_project_memory_skip import configure
from test_send_batch import owner, snapshot

from cc_warehouse import archive, compare, intake, render, send, store
from conftest import basic_session, mark_archive, run_cli, subagent_meta, subagent_session


def whys(night: compare.Night) -> list[str]:
    return [one.why for one in night.reasons]


# --- what makes a night not clean ------------------------------------------------------


@pytest.mark.parametrize("side", ["mac", "server"])
def test_a_sweep_with_failures(pair: Pair, side: str) -> None:
    beat: dict[str, object] = {"failed": 2}
    night = pair.night(mac=beat) if side == "mac" else pair.night(server=beat)
    assert whys(night) == [compare.SWEEP_FAILED]
    assert (night.clean, night.in_a_row) == (False, 0)
    assert f"{side}: 2" in night.line()


def test_two_ccw_versions(pair: Pair) -> None:
    night = pair.night(server={"ccw_version": "0.1.17"})
    assert whys(night) == [compare.TWO_VERSIONS]
    assert "ccw 0.1.16 on the Mac and 0.1.17 on the server" in night.line()


def test_a_ccw_version_that_changes_during_the_count(pair: Pair) -> None:
    assert pair.night().clean
    new: dict[str, object] = {"ccw_version": "0.1.17"}
    night = pair.night(1, mac=new, server=new)
    assert (whys(night), night.in_a_row) == ([compare.NEW_VERSION], 0)
    assert pair.night(2, mac=new, server=new).in_a_row == 1


def test_a_server_sweep_that_began_too_early(pair: Pair) -> None:
    early = (FIRST_NIGHT + timedelta(minutes=10)).isoformat()
    assert compare.SWEEP_ORDER in whys(pair.night(server={"started_at": early}))


def test_a_night_without_a_send(pair: Pair) -> None:
    pair.clock[0] = FIRST_NIGHT - timedelta(hours=1)
    pair.send()
    assert whys(pair.night(sent=False)) == [compare.NO_RECEIPT]


def test_a_send_taken_in_after_the_servers_sweep_began_is_not_this_nights(pair: Pair) -> None:
    pair.clock[0] = FIRST_NIGHT + timedelta(hours=4)
    pair.send()
    assert whys(pair.night(sent=False)) == [compare.NO_RECEIPT]


def in_parts(pair: Pair, *, stop_after: int = 9) -> list[str]:
    """A send cut into one batch a file, that may stop part way."""
    for n in range(3):
        pair.write(pair.home, f"{PROJECT}/{n}{UUID[1:]}.jsonl", more(str(n)))
    left = iter(range(stop_after))
    try:
        send.send(
            [send.Home(".claude", pair.home)],
            pair.place / "drop",
            pair.top / "note",
            receipt=None,
            max_files=1,
            go_on=lambda: next(left, None) is not None,
        )
    except send.CutShort:
        pass
    return [one.batch for one in intake.take(pair.place)]


def test_a_send_that_stopped_part_way_is_not_a_whole_send(pair: Pair) -> None:
    pair.clock[0] = FIRST_NIGHT + timedelta(minutes=25)
    assert len(in_parts(pair, stop_after=2)) == 2
    assert compare.SEND_PART in whys(pair.night(sent=False))


def test_a_send_in_parts_that_all_came_is_whole(pair: Pair) -> None:
    pair.clock[0] = FIRST_NIGHT + timedelta(minutes=25)
    assert len(in_parts(pair)) == 3
    assert compare.SEND_PART not in whys(pair.night(sent=False))


@pytest.mark.parametrize(
    "said",
    [
        {"began": (FIRST_NIGHT + timedelta(minutes=5)).isoformat()},
        {"began": "yesterday"},
        {"began": "2026-01-01T00:00:00"},
        {"of": 0},
        {"of": 2},
    ],
)
def test_a_send_that_began_during_the_sweep_or_cannot_say_so_does_not_count(
    pair: Pair, said: dict[str, object]
) -> None:
    """Its first files were read before the sweep had ended."""
    pair.clock[0] = FIRST_NIGHT + timedelta(minutes=25)
    pair.home.mkdir(parents=True)
    send.send([send.Home(".claude", pair.home)], pair.place / "drop", pair.top / "note",
              receipt=None, full=True)
    (path,) = (pair.place / "drop").glob("batch-*/list.json")
    path.write_text(json.dumps({**json.loads(path.read_bytes()), **said}))
    assert intake.take(pair.place)[-1].ok
    assert whys(pair.night(sent=False)) == [compare.SEND_PART]


def refused_send(pair: Pair) -> None:
    pair.clock[0] = FIRST_NIGHT + timedelta(minutes=25)
    pair.write(pair.home, f"{PROJECT}/{MAIN}", BASE)
    send.send(
        [send.Home(".claude", pair.home)], pair.place / "drop", pair.top / "note", receipt=None
    )
    (file,) = (pair.place / "drop").glob(f"batch-*/files/.claude/{PROJECT}/{MAIN}")
    file.write_bytes(b"damaged")
    assert not intake.take(pair.place)[-1].ok


def test_a_file_that_was_refused_and_never_came(pair: Pair) -> None:
    refused_send(pair)
    night = pair.night(sent=False)
    assert whys(night) == [compare.SEND_FAILED]


def test_a_refused_file_that_a_later_send_brought_is_settled(pair: Pair) -> None:
    refused_send(pair)
    assert pair.night().clean


def test_a_list_that_could_not_be_used_is_not_settled_by_an_empty_send(pair: Pair) -> None:
    pair.clock[0] = FIRST_NIGHT + timedelta(minutes=25)
    batch = pair.place / "drop" / f"{send.batch_time(send.now())}-abcdef"
    batch.mkdir(parents=True)
    (batch / "list.json").write_bytes(b"{")
    intake.take(pair.place)
    assert whys(pair.night()) == [compare.SEND_FAILED]


@pytest.mark.parametrize("damage", [b"", b"[]", b"{}", b'{"at": "x", "started_at": "y"}'])
def test_a_heartbeat_that_cannot_be_read(pair: Pair, damage: bytes) -> None:
    pair.night()
    (pair.server / "_heartbeat.json").write_bytes(damage)
    night = compare.night(pair.mac, pair.server, pair.place, pair.state, zone="UTC")
    assert whys(night) == [compare.NO_HEARTBEAT]
    assert (night.night, night.clean, night.in_a_row) == (None, False, 0)


def test_an_archive_that_is_not_there(pair: Pair) -> None:
    pair.night()
    (pair.server / "_archive-root.json").rename(pair.top / "aside")
    night = compare.night(pair.mac, pair.server, pair.place, pair.state, zone="UTC")
    assert whys(night) == [compare.NO_ARCHIVE]
    assert "aside" not in night.phone_line()


def test_two_empty_archives_are_not_a_clean_night(pair: Pair) -> None:
    for root in (pair.mac, pair.server):
        (root / LABEL).rename(pair.top / f"aside-{root.name}")
    assert whys(pair.night()) == [compare.NO_ARCHIVE]


def test_an_archive_is_never_compared_with_itself(pair: Pair) -> None:
    for folders in (
        (pair.mac, pair.mac, pair.place, pair.state),
        (pair.mac, pair.server, pair.place, pair.mac / "state"),
        (pair.mac, pair.server, pair.server, pair.state),
    ):
        with pytest.raises(ValueError, match="overlap"):
            compare.night(*folders, zone="UTC")


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
@pytest.mark.parametrize("rel", [FOLDER, f"{FOLDER}/tool-results", f"{LABEL}/_memory"])
def test_a_folder_that_cannot_be_read(pair: Pair, rel: str) -> None:
    pair.both(f"{FOLDER}/tool-results/t.txt", b"x")
    pair.both(f"{LABEL}/_memory/MEMORY.md", b"x")
    folder = pair.server / rel
    folder.chmod(0)
    try:
        night = pair.night()
    finally:
        folder.chmod(0o700)
    assert compare.UNREAD in whys(night)
    assert not night.clean


@pytest.mark.parametrize("rel", [f"{FOLDER}/tool-results/t.txt", "link.txt"])
def test_a_link_is_never_followed_and_never_passes(pair: Pair, rel: str) -> None:
    (pair.top / "secret").write_bytes(b"x")
    for root in (pair.mac, pair.server):
        path = root / rel
        path.parent.mkdir(exist_ok=True)
        path.symlink_to(pair.top / "secret")
    assert set(whys(pair.night())) == {compare.UNREAD}


def test_a_damaged_manifest_is_a_folder_that_cannot_be_read(pair: Pair) -> None:
    pair.both(f"{FOLDER}/manifest.json", b"{")
    assert whys(pair.night()) == [compare.UNREAD]


def test_an_archive_that_moves_while_it_is_compared(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    pair.night()
    real = compare._compare  # pyright: ignore[reportPrivateUsage]

    def then_a_sweep(*args: object) -> tuple[int, int]:
        found = real(*args)  # pyright: ignore[reportArgumentType]
        pair.beat(pair.server, FIRST_NIGHT + timedelta(hours=9))
        return found

    monkeypatch.setattr(compare, "_compare", then_a_sweep)
    night = compare.night(pair.mac, pair.server, pair.place, pair.state, zone="UTC")
    assert whys(night) == [compare.MOVED]


# --- the count -------------------------------------------------------------------------


def test_clean_nights_in_a_row_and_the_start_again(pair: Pair) -> None:
    assert [pair.night(day).in_a_row for day in range(3)] == [1, 2, 3]
    assert pair.night(3, mac={"failed": 1}).in_a_row == 0
    assert [pair.night(day).in_a_row for day in (4, 5)] == [1, 2]


def test_a_night_that_never_ran_breaks_the_row(pair: Pair) -> None:
    assert pair.night(0).in_a_row == 1
    assert pair.night(2).in_a_row == 1


def test_a_second_run_of_a_night_counts_once_and_never_better(pair: Pair) -> None:
    assert [pair.night().in_a_row, pair.night().in_a_row] == [1, 1]
    assert pair.night(1, mac={"failed": 1}).in_a_row == 0
    night = pair.night(1)
    assert (whys(night), night.in_a_row) == ([compare.ALREADY_NOT], 0)
    assert pair.night(2).in_a_row == 1


def test_a_second_run_of_a_night_does_not_age_what_is_still_open(pair: Pair) -> None:
    pair.session(BASE + more("later"), BASE)
    assert pair.night().clean
    assert pair.night().clean


def test_an_earlier_night_is_refused(pair: Pair) -> None:
    pair.night(3)
    with pytest.raises(ValueError, match="later night"):
        pair.night(2)


def test_a_compare_that_was_cut_leaves_no_night(
    pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert pair.night(0).clean

    def cut(*args: object) -> tuple[int, int]:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(compare, "_compare", cut)
        with pytest.raises(KeyboardInterrupt):
            pair.night(1)
    assert list(json.loads((pair.state / "nights.json").read_bytes())["nights"]) == ["2026-01-10"]
    assert pair.night(2).in_a_row == 1


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
def test_what_was_still_open_is_remembered_past_a_night_that_could_not_read_it(
    pair: Pair,
) -> None:
    pair.session(BASE + more("later"), BASE)
    assert pair.night(0).clean
    (pair.server / FOLDER).chmod(0)
    try:
        assert whys(pair.night(1)) == [compare.UNREAD]
    finally:
        (pair.server / FOLDER).chmod(0o700)
    assert [one.why for one in pair.night(2).unexplained] == [compare.NOT_CLEARED]


@pytest.mark.parametrize("damage", [b"", b"{", b"[]", b'{"format": 9}'])
def test_a_damaged_count_is_said_and_starts_again(pair: Pair, damage: bytes) -> None:
    """What the server ever held was in that file, so that night cannot tell a loss."""
    assert [pair.night(day).in_a_row for day in range(2)] == [1, 2]
    (pair.state / "nights.json").write_bytes(damage)
    night = pair.night(2)
    assert (whys(night), night.in_a_row) == ([compare.NO_MEMORY], 0)
    assert pair.night(3).in_a_row == 1


def test_a_second_sweep_later_that_day_does_not_make_the_night(pair: Pair) -> None:
    late: dict[str, object] = {
        "started_at": (FIRST_NIGHT + timedelta(hours=8, minutes=50)).isoformat(),
        "at": (FIRST_NIGHT + timedelta(hours=9)).isoformat(),
    }
    server: dict[str, object] = {
        "started_at": (FIRST_NIGHT + timedelta(hours=10)).isoformat(),
        "at": (FIRST_NIGHT + timedelta(hours=11)).isoformat(),
    }
    assert compare.SWEEP_LATE in whys(pair.night(mac=late, server=server))


def test_a_night_is_dated_in_the_archives_zone(tmp_path: Path, pair: Pair) -> None:
    zone = "Pacific/Auckland"
    (pair.mac / "_archive-root.json").rename(tmp_path / "aside")
    mark_archive(pair.mac, zone)
    pair.same_marker()
    start = FIRST_NIGHT.replace(hour=13)  # 2 AM the next day there
    pair.clock[0] = start + timedelta(minutes=30)
    pair.send()
    pair.beat(pair.mac, start)
    pair.beat(pair.server, start + timedelta(hours=3))
    night = compare.night(pair.mac, pair.server, pair.place, pair.state, zone=zone)
    assert night.night == start.astimezone(ZoneInfo(zone)).date()
    assert str(night.night) == "2026-01-11"


# --- the lines -------------------------------------------------------------------------


def test_the_nights_line(pair: Pair) -> None:
    pair.write(pair.server, f"{FOLDER}/tool-results/a\nb.txt", b"planted")
    for number in range(6):
        pair.write(pair.mac, f"stray-{number}\n.txt", b"x")
    night = pair.night()
    line = night.line()
    assert "\n" not in line
    assert line.startswith("2026-01-10, clean no, 0 in a row, ccw 0.1.16 on the Mac")
    assert "1 sessions compared" in line
    for kind in compare.KINDS:
        assert f"{kind} {night.counts[kind]}" in line
    assert "unexplained 7" in line
    assert FOLDER in line
    assert [f"stray-{number}" in line for number in range(6)] == [True] * 4 + [False] * 2


def test_the_phone_line_has_counts_and_no_names(pair: Pair) -> None:
    pair.write(pair.server, f"{FOLDER}/tool-results/planted.txt", b"planted")
    pair.both(f"{LABEL}/20260105-100000+0000_{OTHER}/manifest.json", b"{")
    phone = pair.night(mac={"failed": 3}).phone_line()
    assert phone.startswith("2026-01-10, clean no, 0 in a row, 1 sessions, 1 unexplained: ")
    for name in (UUID, OTHER, LABEL, "planted", "/", str(pair.top)):
        assert name not in phone


# --- a made-up archive of a few hundred folders ----------------------------------------


def test_one_planted_difference_of_each_kind_among_hundreds(pair: Pair) -> None:
    """Every kind at once, each in a session of its own, and three that are none."""

    def uuid(number: int) -> str:
        return f"{number:08x}-2222-4222-8222-222222222222"

    def place(root: Path, number: int, data: bytes) -> str:
        found = archive.write_session_folder(
            root, f"p{number % 7}", data, render.RenderOptions(), "UTC", fallback_stem="x"
        )
        for path in found.directory.rglob("*"):
            os.utime(path, (1_700_000_000, 1_700_000_000))
        return found.directory.relative_to(root).as_posix()

    folders: dict[int, str] = {}
    for number in range(300):
        for root in (pair.mac, pair.server):
            folders[number] = place(root, number, basic_session(session_id=uuid(number)))
    project = "projects/-home-alice-p"

    def data(number: int) -> bytes:
        return basic_session(session_id=uuid(number))

    grown = data(1) + more("later", uuid(1))
    place(pair.server, 1, grown)
    place(pair.mac, 2, data(2) + owner())
    pair.write(pair.server, f"{folders[3]}/tool-results/t.txt", b"tool")
    pair.write(pair.server, f"{folders[4]}/origin.json", b"{}")
    pair.write(pair.mac, "p5/_memory-history/M.md/0123456789ab.md", b"old")
    os.utime(pair.server / folders[6] / f"{uuid(6)}.jsonl", (5, 5))
    env = data(7) + snapshot("/home/alice/.env", "env@v1")
    for root in (pair.mac, pair.server):
        place(root, 7, env)
    for number, name in ((7, "env@v1"), (8, "abc@v1"), (9, "abc@v1")):
        pair.write(pair.mac, f"{folders[number]}/file-history/{name}", b"code")
    place(pair.mac, 400, data(400))
    pair.write(pair.mac, f"{folders[13]}/custom-title.json", b'{"customTitle": "old"}')
    title = b'{"customTitle": "new"}'
    pair.write(pair.server, f"{folders[13]}/custom-title.json", title)
    made, used = "2026-01-10T01:00:00.000Z", "2026-01-10T04:00:00.000Z"
    draft = {"sessionId": uuid(14), "createdAt": made, "precomputedAtUuid": "u-14"}
    boundary = {"type": "system", "subtype": "compact_boundary", "timestamp": used}
    for root in (pair.mac, pair.server):
        point = {**boundary, "subtype": "local_command", "uuid": "u-14"}
        rows = [{**row, "sessionId": uuid(14)} for row in (point, boundary)]
        place(root, 14, data(14) + b"".join(json.dumps(row).encode() + b"\n" for row in rows))
    pair.write(pair.mac, f"{folders[14]}/precompact.json", json.dumps(draft).encode())
    # None of the kinds: a planted session, a lost side file, two that went apart.
    planted = place(pair.server, 500, data(500))
    pair.write(pair.mac, f"{folders[10]}/todos/{uuid(10)}-agent-x.json", b"[]")
    place(pair.mac, 11, data(11) + more("mine", uuid(11)))
    place(pair.server, 11, data(11) + more("theirs", uuid(11)))
    pair.send(
        {
            f"{project}/{uuid(1)}.jsonl": grown,
            f"{project}/{uuid(3)}/tool-results/t.txt": b"tool",
            f"{project}/{uuid(7)}.jsonl": env,
            f"{project}/{uuid(9)}.jsonl.zst": b"packed",
            f"{project}/{uuid(12)}.jsonl": data(12),
            f"{project}/{uuid(12)}.jsonl.zst": b"stands for the same",
            f"{project}/{uuid(13)}/custom-title.json": title,
        }
    )
    night = pair.night(unpack=lambda path: data(12), other_homes=(uuid(400),))
    assert night.sessions == 303
    assert kinds(night) == {kind: 1 for kind in compare.KINDS}
    assert {(one.name, one.why) for one in night.unexplained} == {
        (planted, compare.NO_LIST),
        (folders[10], compare.SERVER_LACKS),
        (folders[11], compare.BOTH_LACK),
    }


# --- the real sweep on both sides ------------------------------------------------------


def test_the_real_sweep_of_both_sides_makes_a_clean_night(
    pair: Pair, tmp_path: Path, ccw_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Mac sweeps its own files; the server sweeps what the intake kept of them."""
    agent = "a94d30c1d877f964d"
    beside = f"{PROJECT}/{OTHER}"
    named = basic_session(session_id=OTHER) + snapshot("/home/alice/widget/a.py", "abc@v1")
    prompt = json.dumps(
        {"sessionId": OTHER, "pastedContents": {"1": {"id": 1, "contentHash": "0123456789abcdef"}}}
    ).encode()
    files = {
        f"{beside}.jsonl": named,
        f"{beside}/subagents/agent-{agent}.jsonl": subagent_session(agent, OTHER),
        f"{beside}/subagents/agent-{agent}.meta.json": subagent_meta(),
        f"{beside}/tool-results/t.txt": b"tool output",
        f"{beside}/custom-title.json": b'{"customTitle": "x"}',
        f"{PROJECT}/memory/MEMORY.md": b"# notes\n",
        f"file-history/{OTHER}/abc@v1": b"old code",
        "paste-cache/0123456789abcdef.txt": b"pasted",
        f"todos/{OTHER}-agent-{OTHER}.json": b"[]",
        "history.jsonl": prompt + b"\n",
    }
    pair.clock[0] = FIRST_NIGHT + timedelta(minutes=30)
    receipt = pair.send(files)
    assert receipt.ok

    def sweep(root: Path, source: Path) -> None:
        monkeypatch.setenv("CCW_ROOT", str(tmp_path / f"warehouse-{root.name}"))
        ccw_env["CCW_ROOT"] = str(tmp_path / f"warehouse-{root.name}")
        configure(ccw_env, root, keep_objects=False)
        monkeypatch.setenv("XDG_CONFIG_HOME", ccw_env["XDG_CONFIG_HOME"])
        done = run_cli(["sweep", "--source", str(source / "projects")])
        assert done.code == 0, done

    sweep(pair.mac, pair.home)
    sweep(pair.server, pair.place / "keep/.claude")
    assert len(list(pair.mac.rglob("*.jsonl"))) >= 5
    night = pair.night()
    assert night.unexplained == ()
    assert night.reasons == ()
    assert night.sessions >= 1
    assert store.sha256_hex(named) == store.sha256_file(
        next(pair.server.glob(f"*/*_{OTHER}/{OTHER}.jsonl"))
    )
