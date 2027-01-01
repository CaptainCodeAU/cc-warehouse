"""Oracle tests: what a machine that asks still does itself (#11540, stage 3): search the
other machines' archives, and share or open a session from the read-only view."""

import json
import sqlite3
import tempfile
from collections.abc import Generator, Sequence
from pathlib import Path

import ask_world
import pytest
from ask_world import UUID_A, World, talk

from cc_warehouse import notify
from conftest import mark_archive, run_ccw, run_cli, tree_snapshot, write_transcript

ANSWERED_BADLY = 3
WRONG_USE = 2
OTHER = "cccccccc-1111-2222-3333-444444444444"


@pytest.fixture()
def world(
    ccw_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[World]:
    yield from ask_world.make(ccw_env, tmp_path, monkeypatch)


# --- other machines' archives, which this machine still indexes ------------------------


@pytest.fixture()
def two(world: World, tmp_path: Path) -> World:
    """This Mac's own root is the server's now; `laptop` is another machine's."""
    mine, laptop = tmp_path / "mac-old-archive", mark_archive(tmp_path / "laptop")
    folder = laptop / "widget" / f"20260107-100000+0000_{OTHER}"
    folder.mkdir(parents=True)
    words = "a zebra on the laptop, zebra zebra"
    (folder / f"{OTHER}.jsonl").write_bytes(talk(OTHER, words, "2026-01-07T10:00"))
    world.configure(
        f'to = "ask@box.example"\nkey = "/keys/ask"\nmachine = "mac"\nview = "{world.archive}"',
        f'[search.roots.mac]\npath = "{mine}"\n[search.roots.laptop]\npath = "{laptop}"',
    )
    updated = world.asks("search", "--update")
    assert updated.code == 0, updated.err
    assert "laptop: 1 folder(s), 1 read" in updated.out
    assert "mac: left alone" in updated.out
    assert not mine.exists()
    return world


def _machines(out: str) -> list[str]:
    return [one.split()[0] for one in out.splitlines() if one[0] != " " and "s:" in one]


def test_a_search_gives_both_halves_in_one_list(two: World) -> None:
    result = two.asks("search", "zebra")
    assert (result.code, result.err) == (0, "")
    assert sorted(_machines(result.out)) == ["laptop", "mac", "mac"]
    assert "search: 3 of 3 matching sessions shown" in result.out
    messages = two.asks("search", "zebra", "--messages")
    assert "search: 6 of 6 matching messages shown" in messages.out


def test_the_limit_is_for_the_whole_list(two: World) -> None:
    result = two.asks("search", "zebra", "--limit", "2")
    assert len(_machines(result.out)) == 2
    assert "search: 2 of 3 matching sessions shown" in result.out
    assert two.asks("search", "zebra", "--limit=2") == result


def test_a_machine_that_is_named_is_the_only_one_asked(two: World) -> None:
    laptop = two.asks("search", "zebra", "--machine", "laptop")
    assert (laptop.code, _machines(laptop.out), two.calls()) == (0, ["laptop"], [])
    mac = two.asks("search", "zebra", "--machine", "mac")
    assert (mac.code, _machines(mac.out)) == (0, ["mac", "mac"])
    assert len(two.calls()) == 1


def test_without_the_server_the_other_half_is_shown_and_the_gap_named(two: World) -> None:
    two.fault("away")
    result = two.asks("search", "zebra")
    assert (result.code, _machines(result.out)) == (ANSWERED_BADLY, ["laptop"])
    assert result.err.startswith("search: MISSING mac: the server did not answer")
    assert len(result.err.splitlines()) == 1


def test_without_the_index_here_the_servers_half_is_shown_and_the_gap_named(
    two: World,
) -> None:
    (Path(two.mac["CCW_ROOT"]) / "search.sqlite").rename(two.top / "gone")
    result = two.asks("search", "zebra")
    assert (result.code, _machines(result.out)) == (ANSWERED_BADLY, ["mac", "mac"])
    assert result.err.startswith("search: MISSING laptop: no search index yet")
    two.fault("away")
    neither = two.asks("search", "zebra")
    assert (neither.code, neither.out) == (ANSWERED_BADLY, "")
    assert len(neither.err.splitlines()) == 2


def test_old_rows_of_the_servers_machine_are_kept_and_never_shown(two: World) -> None:
    """The index from before the switch still holds them, for the way back."""
    db = Path(two.mac["CCW_ROOT"]) / "search.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE session SET machine = 'mac'")
    two.asks("search", "--update")
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM session").fetchone() == (2,)
    assert _machines(two.asks("search", "laptop").out) == ["laptop"]


def test_words_that_make_no_sense_are_said_once(two: World) -> None:
    result = two.asks("search", 'bad "fts', "--fts")
    assert (result.code, result.out) == (WRONG_USE, "")
    assert len(result.err.splitlines()) == 1


# --- share and a page, read from the view ----------------------------------------------


def _keys(world: World) -> dict[str, str]:
    with sqlite3.connect(f"file:{world.server_root}/catalog.sqlite?mode=ro", uri=True) as conn:
        rows = conn.execute("SELECT session_uuid, short FROM session").fetchall()
    return {str(uuid): f"s:{short}" for uuid, short in rows}


def _files(top: Path) -> dict[str, bytes]:
    return {str(p.relative_to(top)): p.read_bytes() for p in top.rglob("*") if p.is_file()}


@pytest.mark.parametrize("days", [False, True])
def test_a_share_is_the_same_as_one_made_on_the_server(
    world: World, tmp_path: Path, days: bool
) -> None:
    own_env = {**world.server, "TZ": ask_world.MAC_ZONE, "USER": world.mac["USER"]}
    world.open()
    which = ["--since", "2026-01-05", "--until=2026-01-05"] if days else [_keys(world)[UUID_A]]
    own = run_ccw(["share", *which, "--out", str(tmp_path / "own")], own_env)
    asked = world.asks("share", *which, "--out", str(tmp_path / "asked"))
    assert (own.code, asked.code, asked.err) == (0, 0, "")
    assert asked.out == own.out.replace(str(tmp_path / "own"), str(tmp_path / "asked"))
    assert _files(tmp_path / "asked") == _files(tmp_path / "own")
    assert sum(one.endswith("conversation.html") for one in _files(tmp_path / "asked")) == 1


def test_a_share_hides_the_identity_of_the_machine_it_is_typed_on(
    world: World, tmp_path: Path
) -> None:
    home = world.mac["HOME"]
    world.open()
    words = f"alice keeps {home}/notes"
    write_transcript(world.server, talk(OTHER, words, "2026-01-08T10:00"), session_id=OTHER)
    swept = run_ccw(["sweep"], world.server)
    assert swept.code == 0, swept.err
    out = tmp_path / "site"
    assert world.asks("share", _keys(world)[OTHER], "--out", str(out)).code == 0
    for name, data in _files(out).items():
        assert home.encode() not in data, name
        assert b"alice keeps" not in data, name
    for _host, _words, _options, question in world.calls():
        assert home not in question


def test_an_exposed_share_still_needs_a_person(world: World, tmp_path: Path) -> None:
    """Both sites are drawn here from the view; a pipe is never consent."""
    out = tmp_path / "site"
    env = {**world.mac, "TMPDIR": str(tmp_path)}
    result = run_ccw(
        ["share", _keys(world)[UUID_A], "--out", str(out), "--EXPOSED"], env, stdin="EXPOSED\n"
    )
    assert result.code == 1
    assert "UNSCRUBBED" in result.err
    assert "aborted, nothing published" in result.err
    assert not out.exists()
    assert not list(tmp_path.glob("ccw-exposed-*"))


def test_a_share_names_a_key_that_has_no_session(world: World, tmp_path: Path) -> None:
    site = tmp_path / "site"
    result = world.asks("share", "s:0123456789ab", _keys(world)[UUID_A], "--out", str(site))
    assert result.code == 1
    assert "skipped s:0123456789ab" in result.err
    assert (site / "index.html").is_file()


def test_a_file_that_is_not_the_servers_copy_is_never_used(world: World, tmp_path: Path) -> None:
    (held,) = world.archive.rglob(f"{UUID_A}.jsonl")
    held.chmod(0o644)
    held.write_bytes(held.read_bytes() + b"\n")
    key = _keys(world)[UUID_A]
    result = world.asks("share", key, "--out", str(tmp_path / "site"))
    assert result.code == 1
    assert f"error on {key}" in result.err
    page = world.asks("render", "--session", key, "--open")
    assert (page.code, page.out) == (1, "")
    assert "not the copy the server named" in page.err


@pytest.fixture()
def opened(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    pages: list[str] = []
    monkeypatch.setattr(notify, "open_page", pages.append)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "mac-temp"))
    (tmp_path / "mac-temp").mkdir()
    return pages


def test_a_page_is_made_in_a_temp_folder_here_and_opened(
    world: World, tmp_path: Path, opened: list[str]
) -> None:
    before = tree_snapshot(world.archive)
    result = run_cli(["render", "--session", _keys(world)[UUID_A], "--open"])
    assert (result.code, result.err) == (0, "")
    folder = Path(result.out.strip())
    assert folder.parent == tmp_path / "mac-temp"
    assert opened == [str(folder / "conversation.html")]
    (stored,) = world.archive.rglob(f"*{UUID_A}/conversation.html")
    assert (folder / "conversation.html").read_bytes() == stored.read_bytes()
    assert tree_snapshot(world.archive) == before


def test_a_page_for_no_session_says_so(world: World, opened: list[str]) -> None:
    result = run_cli(["render", "--session", "s:0123456789ab", "--open"])
    assert (result.code, result.out, opened) == (1, "", [])
    assert result.err == "Error: no stored session for s:0123456789ab\n"


def test_the_hooks_own_render_never_asks(world: World) -> None:
    world.asks("render", "--session", "s:0123456789ab")
    assert world.calls() == []


@pytest.mark.parametrize(
    "args",
    [["share", "s:0123456789ab", "--out", "{}"], ["render", "--session", "s:0123", "--open"]],
)
def test_with_the_view_away_one_line_says_so(
    world: World, tmp_path: Path, args: Sequence[str]
) -> None:
    (tmp_path / "empty").mkdir()
    for view, says in (
        (tmp_path / "empty", "not mounted"),
        (tmp_path / "gone", "not mounted"),
        (None, "[ask].view"),
    ):
        line = "" if view is None else f'\nview = "{view}"'
        world.configure(f'to = "ask@box.example"\nkey = "/keys/ask"{line}')
        result = world.asks(*(one.format(tmp_path / "site") for one in args))
        assert (result.code, result.out) == (ANSWERED_BADLY, "")
        assert says in result.err
        assert len(result.err.splitlines()) == 1
    assert not (tmp_path / "site").exists()
    assert world.calls() == []


def test_a_share_is_never_written_into_the_view(world: World) -> None:
    out = world.archive / "site"
    assert world.asks("share", _keys(world)[UUID_A], "--out", str(out)).code == WRONG_USE
    assert not out.exists()


@pytest.mark.parametrize(
    ("folder", "uuid"),
    [
        ("../../etc", UUID_A),
        ("/etc/x", UUID_A),
        ("a", UUID_A),
        ("a/b/c", UUID_A),
        ("a/..", UUID_A),
        ("a/b", "../../x"),
        ("a/b\0", UUID_A),
        (5, UUID_A),
        ("a/b", 5),
    ],
)
def test_a_place_outside_the_view_is_not_an_answer(
    world: World, tmp_path: Path, folder: object, uuid: object
) -> None:
    sha = "0123456789ab" + "0" * 52
    _refuses(world, tmp_path, [sha, "0123456789ab", "widget", None, None, uuid, folder])


def _refuses(world: World, tmp_path: Path, place: list[object]) -> None:
    row = {
        "answer": 1, "ccw": "x", "refused": None, "exit": 0, "out": "", "err": "",
        "data": {"rows": [place], "absent": []},
    }
    world.fault(f"say {json.dumps(row)}\n")
    result = world.asks("share", "s:0123456789ab", "--out", str(tmp_path / "site"))
    assert result.code == ANSWERED_BADLY
    assert "not a whole answer" in result.err


@pytest.mark.parametrize("sha", ["f" * 64, "0123456789ab" + "0" * 52])
def test_a_session_nobody_asked_for_is_not_an_answer(
    world: World, tmp_path: Path, sha: str
) -> None:
    short = "0123456789ab" if sha[0] == "f" else "0123456789"
    _refuses(world, tmp_path, [sha, short, "widget", None, None, UUID_A, "a/b"])
