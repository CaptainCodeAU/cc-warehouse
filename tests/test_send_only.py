"""Oracle tests: with `send_only`, a session's end only starts a send, and nothing on this
machine writes the archive or the catalogue (#11540, stage 3)."""

import json
import re
from pathlib import Path

import pytest
import send_only_world
from send_only_world import ASK, UUIDS, SendOnly
from test_send_after_session import Children

from cc_warehouse import archive, store
from cc_warehouse.config import load_config
from conftest import hook_payload, mark_archive, run_cli

SENDS = ["send", "--after-session"]


@pytest.fixture()
def world(
    ccw_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> SendOnly:
    return send_only_world.make(ccw_env, tmp_path, monkeypatch)


def end(path: Path) -> str:
    done = run_cli(["hook"], stdin=hook_payload(path, session_id=path.stem))
    assert (done.code, done.err) == (0, "")
    return done.out


def log(world: SendOnly) -> list[dict[str, object]]:
    path = world.remote.root / "logs/capture.jsonl"
    return [json.loads(row) for row in path.read_text().splitlines()] if path.exists() else []


# --- the setting -----------------------------------------------------------------------


def test_it_is_off_unless_the_config_says_so(world: SendOnly) -> None:
    world.configure(only="")
    assert not load_config().send_only
    world.configure(only="send_only = false")
    assert not load_config().send_only
    world.configure()
    config = load_config()
    assert config.send_only and config.send_only_problem is None
    assert config.config_errors == ()


@pytest.mark.parametrize(
    ("only", "text", "names"),
    [
        ("send_only = true", ASK, r"\[send\]"),
        ("send_only = true", f"[send]\nto = 5\n{ASK}", r"\[send\]"),
        ('send_only = "yes"', f'[send]\nto = "a@b"\nkey = "/k"\n{ASK}', "true or false"),
    ],
)
def test_a_setting_that_cannot_work_leaves_the_machine_archiving(
    world: SendOnly,
    monkeypatch: pytest.MonkeyPatch,
    only: str,
    text: str,
    names: str,
) -> None:
    """Never a machine that neither archives nor sends."""
    world.remote.config.write_text(f'{only}\narchive_root = "{world.old}"\n{text}')
    config = load_config()
    assert not config.send_only
    assert config.send_only_problem is not None
    assert re.search(names, config.send_only_problem)
    assert config.send_only_problem in config.config_errors
    Children(monkeypatch)
    assert end(world.session(UUIDS[0])) == "ok: captured\n"
    assert any(name.endswith(f"{UUIDS[0]}.jsonl") for name in world.files())
    world.hook()
    said = run_cli(["doctor"])
    assert said.code == 1
    (row,) = [one for one in said.out.splitlines() if one.startswith("  FAIL send only ")]
    assert re.search(names, row) and "old archive" in row


@pytest.mark.parametrize("ask", ["", "[ask]\nto = 5\n"])
def test_a_wrong_ask_table_never_brings_archiving_back(
    world: SendOnly, monkeypatch: pytest.MonkeyPatch, ask: str
) -> None:
    """It goes on sending. Only the verbs that ask stop, and doctor says why."""
    world.configure(ask=ask)
    world.hook()
    world.session(UUIDS[0])
    assert world.remote.send().code == 0
    before = world.files()
    for verb in (["status"], ["search", "hello"], ["health"]):
        done = run_cli(verb)
        assert (done.code, done.out) == (2, ""), verb
        assert "[ask]" in done.err
    said = run_cli(["doctor"])
    assert said.code == 1
    (row,) = [one for one in said.out.splitlines() if one.startswith("  FAIL")]
    assert row.startswith("  FAIL ask ") and "[ask]" in row
    children = Children(monkeypatch)
    assert end(world.session(UUIDS[1])) == "ok: its send has started\n"
    assert children.verbs() == ["send"]
    assert world.files() == before


def test_once_the_send_table_is_mended_the_sessions_between_are_sent(
    world: SendOnly, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert world.remote.send().code == 0
    good = world.remote.config.read_text()
    world.remote.config.write_text(good.replace('key = "/keys/one"', "key = 5"))
    path = world.session(UUIDS[0])
    with monkeypatch.context() as patch:
        Children(patch)
        assert end(path) == "ok: captured\n"
    assert world.remote.send().code == 3
    world.remote.config.write_text(good)
    assert world.remote.send().code == 0
    assert world.remote.kept()[f"projects/-home-alice-widget/{path.name}"] == path.read_bytes()


# --- the hook --------------------------------------------------------------------------


def test_a_sessions_end_starts_a_send_and_nothing_else(
    world: SendOnly, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = world.files()
    children = Children(monkeypatch)
    path = world.session(UUIDS[0])
    assert end(path) == "ok: its send has started\n"
    assert [one[3:] for one in children.started] == [SENDS]
    assert world.files() == before
    assert world.catalog() is None
    (row,) = log(world)
    assert (row["status"], row["session_uuid"]) == ("ok", path.stem)


def test_a_send_that_cannot_start_is_an_error_and_never_raises(
    world: SendOnly, monkeypatch: pytest.MonkeyPatch
) -> None:
    Children(monkeypatch, broken="send")
    assert end(world.session(UUIDS[0])).startswith("error: ")
    assert [row["status"] for row in log(world)] == ["error"]


def test_a_session_in_a_folder_that_is_not_sent_is_an_error(
    world: SendOnly, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Today's hook takes a session from any folder; a send only knows its homes."""
    children = Children(monkeypatch)
    path = tmp_path / "other-home/projects/-p" / f"{UUIDS[0]}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(send_only_world.talk(UUIDS[0]))
    said = end(path)
    assert said.startswith("error: ") and "extra_sources" in said
    assert str(tmp_path) not in said
    assert children.verbs() == ["send"]
    world.configure(top=f'extra_sources = ["{tmp_path}/other-home/projects"]')
    assert end(path) == "ok: its send has started\n"


def test_a_transcript_that_is_missing_is_an_error(
    world: SendOnly, monkeypatch: pytest.MonkeyPatch
) -> None:
    children = Children(monkeypatch)
    gone = world.remote.home / f"projects/-home-alice-widget/{UUIDS[0]}.jsonl"
    assert end(gone).startswith("error: ")
    assert children.verbs() == ["send"]


def test_the_switch_that_stops_the_hook_still_stops_it(
    world: SendOnly, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CCW_SKIP_HOOK", "1")
    children = Children(monkeypatch)
    assert end(world.session(UUIDS[0])) == "skipped_disabled\n"
    assert children.started == []


def test_a_sessions_end_sends_even_when_the_state_was_lost(world: SendOnly) -> None:
    """Elsewhere it waits for a first `--all`. Here nothing else keeps the session."""
    world.session(UUIDS[0])
    assert run_cli(SENDS).code == 0
    assert len(world.remote.lists()) == 1


# --- the verbs -------------------------------------------------------------------------

JOBS = [
    ["sweep"],
    ["sweep", "--quiet"],
    ["sweep", "--ended", "--quiet"],
    ["repair", "--quiet"],
    ["archive", "--to", "OLD", "--marked"],
    ["list"],
]
REFUSED = [
    ["build"],
    ["build", "--no-config"],
    ["migrate"],
    ["import", "--from", "HOME"],
    ["reindex"],
    ["render", "--session", "s:abc"],
    ["render", "--session=s:abc"],
    ["relocate", "/a", "--to", "/b", "--apply", "--yes"],
    ["project", "rename", "1", "new"],
    ["project", "move", "/a", "/b"],
    ["project", "merge", "1", "2"],
]
ALLOWED = [
    ["sweep", "--dry-run"],
    ["sweep", "--ended", "--dry-run"],
    ["import", "--from", "HOME", "--dry-run"],
    ["reindex", "--dry-run"],
    ["archive", "--to", "OLD", "--verify"],
    ["relocate", "/a", "--to", "/b"],
    ["project", "list"],
    ["verify"],
    ["reconcile"],
    ["doctor"],
    ["version"],
]


def typed(world: SendOnly, args: list[str]) -> list[str]:
    places = {"OLD": str(world.old), "HOME": str(world.remote.home / "projects")}
    return [places.get(one, one) for one in args]


@pytest.fixture()
def lived_in(world: SendOnly) -> SendOnly:
    """A machine with one archived session from before, and one that is new."""
    world.configure(only="")
    world.session(UUIDS[0])
    assert run_cli(["sweep", "--quiet"]).code == 0
    world.configure()
    world.session(UUIDS[1])
    return world


@pytest.mark.parametrize("args", JOBS, ids=" ".join)
def test_a_scheduled_job_ends_well_with_one_line(lived_in: SendOnly, args: list[str]) -> None:
    before = lived_in.files(), lived_in.catalog(), log(lived_in)
    done = run_cli(typed(lived_in, args))
    assert (done.code, done.err) == (0, "")
    assert len(done.out.splitlines()) == 1
    assert f"{args[0]}: skipped: this machine only sends" in done.out
    assert (lived_in.files(), lived_in.catalog(), log(lived_in)) == before


@pytest.mark.parametrize("args", REFUSED, ids=" ".join)
def test_a_verb_that_would_write_refuses_in_one_line(
    lived_in: SendOnly, args: list[str]
) -> None:
    before = lived_in.files(), lived_in.catalog(), log(lived_in)
    done = run_cli(typed(lived_in, args))
    assert (done.code, done.out) == (2, "")
    assert len(done.err.splitlines()) == 1
    assert done.err.startswith("Error: this machine only sends")
    assert ("run it on the server" in done.err) == (args[0] in ("relocate", "project"))
    assert (lived_in.files(), lived_in.catalog(), log(lived_in)) == before


@pytest.mark.parametrize("args", ALLOWED, ids=" ".join)
def test_a_verb_that_only_reads_still_runs(lived_in: SendOnly, args: list[str]) -> None:
    before = lived_in.files(), lived_in.catalog()
    done = run_cli(typed(lived_in, args))
    assert "skipped: " not in done.out and "Error: this machine" not in done.err
    assert (lived_in.files(), lived_in.catalog()) == before


def test_no_other_config_gets_round_it(lived_in: SendOnly, tmp_path: Path) -> None:
    other = tmp_path / "other.toml"
    other.write_text(f'archive_root = "{lived_in.old}"\n')
    assert run_cli(["build", "--config", str(other)]).code == 2


def test_a_companions_child_from_before_the_switch_writes_nothing(
    lived_in: SendOnly, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = lived_in.files(), lived_in.catalog()
    children = Children(monkeypatch)
    path = lived_in.session(UUIDS[1])
    done = run_cli(["companions", "--session", "s:abc", "--transcript", str(path)])
    assert (done.code, done.out, done.err) == (0, "", "")
    assert children.verbs() == ["send"]
    assert (lived_in.files(), lived_in.catalog()) == before


def test_every_verb_is_on_one_side_or_the_other(world: SendOnly) -> None:
    """A new verb must say whether it writes the archive or the catalogue."""
    helped = run_cli(["-h"]).out
    verbs = set(re.findall(r"^  ([a-z]+) ", helped, re.M))
    reads = {
        "hook", "share", "status", "doctor", "health", "reconcile", "verify", "holds",
        "intake", "compare", "search", "send", "answer", "version",
    }
    writes = {one[0] for one in [*JOBS, *REFUSED]}
    assert verbs == reads | writes
    assert not reads & writes


# --- what the archive holds: asked of the view -----------------------------------------


def asked(path: Path) -> str:
    return f"{store.sha256_hex(path.read_bytes())}\t{path}"


def filed(world: SendOnly, root: Path, path: Path) -> None:
    """Put this session into an archive at `root`, as the server's own sweep does."""
    folder = root / "widget" / f"2026-01-05-10-00_{path.stem}"
    folder.mkdir(parents=True)
    (folder / path.name).write_bytes(path.read_bytes())


def test_holds_reads_the_view_and_never_the_old_archive(world: SendOnly) -> None:
    world.configure(view=True)
    mark_archive(world.view)
    old, new = world.session(UUIDS[0]), world.session(UUIDS[1])
    filed(world, world.old, old)
    filed(world, world.view, new)
    done = run_cli(["holds"], stdin=f"{asked(old)}\n{asked(new)}\n")
    assert (done.code, done.out) == (0, f"{asked(new)}\n")


@pytest.mark.parametrize("state", ["not named", "not there", "empty"])
def test_holds_says_nothing_without_the_view(world: SendOnly, state: str) -> None:
    world.configure(view=state != "not named")
    if state == "empty":
        world.view.mkdir()
    path = world.session(UUIDS[0])
    filed(world, world.old, path)
    done = run_cli(["holds"], stdin=f"{asked(path)}\n")
    assert (done.code, done.out) == (2, "")
    assert len(done.err.splitlines()) == 1 and "view" in done.err


def test_holds_is_as_before_without_the_setting(world: SendOnly) -> None:
    world.configure(only="", view=True)
    mark_archive(world.view)
    path = world.session(UUIDS[0])
    filed(world, world.old, path)
    assert run_cli(["holds"], stdin=f"{asked(path)}\n").out == f"{asked(path)}\n"


# --- on the server ---------------------------------------------------------------------


def test_a_rename_made_on_the_server_outlives_the_next_sweep(world: SendOnly) -> None:
    """Renames are made there now. The same session, sent again longer, must not come
    back under its old label. This machine plays the server."""
    world.configure(only="", ask="")
    path = world.session(UUIDS[0])
    assert run_cli(["sweep", "--quiet"]).code == 0
    ids = {row.split("\t")[1]: row.split("\t")[0]
           for row in run_cli(["project", "list"]).out.splitlines()}
    (old,) = {one.parent.parent.name for one in world.old.rglob(path.name)}
    assert run_cli(["project", "rename", ids[old], "gadget"]).code == 0
    with path.open("ab") as more:
        more.write(
            b'{"type":"user","timestamp":"2026-01-05T11:00:00.000Z","sessionId":"%s",'
            b'"message":{"role":"user","content":"more"}}\n' % UUIDS[0].encode()
        )
    world.session(UUIDS[1])
    for _ in range(2):
        assert run_cli(["sweep", "--quiet"]).code == 0
    there = {(one.parent.parent.name, one.stem, one.read_bytes() == path.read_bytes())
             for name in UUIDS[:2] for one in world.old.rglob(f"{name}.jsonl")}
    # A rename moves no folder, here or anywhere: what was there before stays as it was.
    assert there == {
        ("gadget", UUIDS[0], True), ("gadget", UUIDS[1], False), (old, UUIDS[0], False),
    }


# --- the way back ----------------------------------------------------------------------


def sessions_in(root: Path) -> list[str]:
    """The session of each folder that holds its own transcript."""
    found = [path for path in root.glob("*/*/*.jsonl") if path.parent.name.endswith(path.stem)]
    return sorted(path.stem for path in found)


def test_the_way_back_files_every_session_once(
    world: SendOnly, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.hook()
    world.configure(only="")
    for uuid in UUIDS[:3]:
        world.session(uuid)
    assert run_cli(["sweep", "--quiet"]).code == 0
    archived = [*UUIDS[:3]]
    assert [one for one in sessions_in(world.old) if one in UUIDS] == archived

    world.configure()
    for uuid in UUIDS[3:]:
        path = world.session(uuid)
        with monkeypatch.context() as patch:
            children = Children(patch)
            assert end(path) == "ok: its send has started\n"
            assert children.verbs() == ["send"]
        assert run_cli(SENDS).code == 0
        assert run_cli(["sweep", "--quiet"]).code == 0
    assert [one for one in sessions_in(world.old) if one in UUIDS] == archived
    world.remote.send()
    for uuid in UUIDS[3:]:
        assert f"projects/-home-alice-widget/{uuid}.jsonl" in world.remote.kept()

    world.configure(only="", ask="")
    assert run_cli(["sweep", "--quiet"]).code == 0
    assert [one for one in sessions_in(world.old) if one in UUIDS] == UUIDS
    checked = run_cli(["archive", "--to", str(world.old), "--verify"])
    assert checked.code == 0, checked.out + checked.err
    assert run_cli(["doctor"]).code == 0
    assert archive.root_problem(world.old, "UTC", warehouse_root=world.remote.root) is None
