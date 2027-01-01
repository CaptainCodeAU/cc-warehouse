"""A Mac that only asks, and a stand-in server that holds the archive (#11540).

`ccw answer` runs there as the real one will: a login of its own, whose archive root is a
folder with the marker and the heartbeat and no session in it, whose home is an empty
temp folder, and which may write nowhere else."""

import json
import os
import stat
import sys
from collections.abc import Generator, Mapping
from pathlib import Path
from typing import cast

import pytest

from conftest import (
    TESTS_ROOT,
    CliResult,
    entry,
    hook_payload,
    jsonl,
    mark_archive,
    run_ccw,
    settle_companions,
    settle_render,
    write_transcript,
)

MAC_ZONE = "Australia/Melbourne"
UUID_A = "aaaaaaaa-1111-2222-3333-444444444444"
UUID_B = "bbbbbbbb-1111-2222-3333-444444444444"
PLACE = f"{TESTS_ROOT.parent / 'src'}"


def talk(uuid: str, words: str, at: str) -> bytes:
    return jsonl(
        entry("user", words, f"{at}:00.000Z", session_id=uuid),
        entry(
            "assistant",
            [{"type": "text", "text": f"Answer about {words}"}],
            f"{at}:05.000Z",
            session_id=uuid,
        ),
    )


class World:
    """`mac` and `server` are whole environments, with nothing shared but PATH."""

    def __init__(self, env: Mapping[str, str], tmp_path: Path) -> None:
        self.top = tmp_path / "ask-world"
        self.mac = {**env, "TZ": MAC_ZONE, "CCW_STAND_IN": str(self.top), "PYTHONPATH": PLACE}
        self.server_home = tmp_path / "server-home"
        self.archive = tmp_path / "server-archive"
        self.seen = tmp_path / "server-seen"
        self.answer_home = tmp_path / "answer-home"
        self.answer_config = tmp_path / "answer-config"
        self.server = {
            "HOME": str(self.server_home),
            "USER": "keeper",
            "PATH": env["PATH"],
            "CCW_ROOT": str(tmp_path / "server-warehouse"),
            "CCW_DESKTOP_ALERTS": "0",
            "TZ": "UTC",
            "PYTHONPATH": PLACE,
        }
        self.answering = {
            **self.server,
            "HOME": str(self.answer_home),
            "TMPDIR": str(self.answer_home),
            "XDG_CONFIG_HOME": str(self.answer_config),
            "USER": "answerer",
        }
        self._modes: list[tuple[Path, int]] = []

    @property
    def server_root(self) -> Path:
        return Path(self.server["CCW_ROOT"])

    def configure(self, text: str = "", more: str = "") -> None:
        text = text or f'to = "ask@box.example"\nkey = "/keys/ask"\nview = "{self.archive}"'
        path = Path(self.mac["HOME"]) / ".config/cc-warehouse/config.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"[ask]\n{text}\n{more}\n")

    def fault(self, kind: str) -> None:
        (self.top / "fault").write_text(kind)

    def calls(self) -> list[tuple[str, list[str], list[str], str]]:
        """Each ssh call: the host, its words, the options, the question."""
        try:
            rows = (self.top / "calls").read_text().splitlines()
        except FileNotFoundError:
            return []
        return [cast("tuple[str, list[str], list[str], str]", tuple(json.loads(r))) for r in rows]

    def asks(self, *args: str) -> CliResult:
        return run_ccw(list(args), self.mac)

    def there(self, *args: str) -> CliResult:
        """The same verb typed on the server itself, by the login that answers, in the
        Mac's time zone."""
        return run_ccw(list(args), {**self.answering, "TZ": MAC_ZONE})

    def shut(self) -> None:
        """Take every right to write away from what the answering login may only read."""
        for top in (self.server_root, self.seen, self.answer_config):
            for path in [top, *top.rglob("*")]:
                mode = stat.S_IMODE(path.stat().st_mode)
                self._modes.append((path, mode))
                path.chmod(mode & ~0o222)

    def open(self) -> None:
        for path, mode in self._modes:
            path.chmod(mode)
        self._modes.clear()

    def mac_log(self) -> list[dict[str, object]]:
        path = Path(self.mac["CCW_ROOT"]) / "logs/capture.jsonl"
        if not path.exists():
            return []
        return [cast("dict[str, object]", json.loads(r)) for r in path.read_text().splitlines()]


def make(
    env: Mapping[str, str], tmp_path: Path, patch: pytest.MonkeyPatch
) -> Generator[World]:
    world = World(env, tmp_path)
    programs = world.top / "bin"
    programs.mkdir(parents=True)
    text = (TESTS_ROOT / "ask_stand_in.py").read_text()
    (programs / "ssh").write_text(f"#!{sys.executable}\n{text}")
    (programs / "ssh").chmod(0o755)
    (world.top / "server-env.json").write_text(json.dumps(world.answering))
    world.mac["PATH"] = f"{programs}{os.pathsep}{env['PATH']}"
    for name in ("PATH", "TZ", "CCW_STAND_IN", "PYTHONPATH"):
        patch.setenv(name, world.mac[name])
    (world.server_home / ".claude/projects").mkdir(parents=True)
    mark_archive(world.archive)
    settings = world.server_home / ".config/cc-warehouse/config.toml"
    settings.parent.mkdir(parents=True)
    settings.write_text(f'archive_root = "{world.archive}"\n')
    for uuid, words, at in (
        (UUID_A, "the zebra crossing", "2026-01-05T10:00"),
        (UUID_B, "a late zebra", "2026-01-05T20:00"),
    ):
        path = write_transcript(world.server, talk(uuid, words, at), session_id=uuid)
        done = run_ccw(["hook"], world.server, stdin=hook_payload(path, session_id=uuid))
        assert done.code == 0, done.err
    settle_render(world.server_root, 2)
    settle_companions(world.server, 2)
    updated = run_ccw(["search", "--update"], world.server)
    assert updated.code == 0, updated.err
    world.answer_home.mkdir()
    mark_archive(world.seen)
    (world.seen / "_heartbeat.json").write_text("{}\n")
    settings = world.answer_config / "cc-warehouse/config.toml"
    settings.parent.mkdir(parents=True)
    settings.write_text(f'archive_root = "{world.seen}"\n')
    world.configure()
    world.shut()
    yield world
    world.open()
