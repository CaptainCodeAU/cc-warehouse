"""A made-up machine and a stand-in server, for the tests of `ccw send` (#11540)."""

import json
import os
import shutil
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import cast

import pytest
from test_send_batch import GOOD, Row, files_under

from cc_warehouse import intake, notify, sending
from conftest import TESTS_ROOT, CliResult, run_cli

PLACE = f"{TESTS_ROOT}{os.pathsep}{TESTS_ROOT.parent / 'src'}"


class Remote:
    """`home` is the machine's `.claude`; `box` is the server's folder for it."""

    def __init__(self, env: Mapping[str, str], tmp_path: Path) -> None:
        self.home = Path(env["HOME"]) / ".claude"
        self.root = Path(env["CCW_ROOT"])
        self.config = Path(env["HOME"]) / ".config/cc-warehouse/config.toml"
        self.world = tmp_path / "stand-in"
        self.box = self.world / "box"
        self.alerts: list[tuple[str, str]] = []
        self.pauses = 0

    def write(self, rel: str, data: bytes) -> Path:
        path = self.home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def configure(self, extra: str = "", top: str = "") -> None:
        self.config.parent.mkdir(parents=True, exist_ok=True)
        self.config.write_text(
            f'{top}\n[send]\nto = "drop@box.example"\nkey = "/keys/one"\n{extra}\n'
        )

    def faults(self, *rows: str) -> None:
        """What goes wrong at which call, counted from the next one."""
        done = len(self.calls())
        out: list[str] = []
        for row in rows:
            when, kind = row.split(maxsplit=1)
            out.append(f"{when if when == '*' else done + int(when)} {kind}")
        (self.world / "faults").write_text("\n".join(out))

    def calls(self) -> list[list[str]]:
        """Each ssh call: the host, what was asked, then the options."""
        try:
            rows = (self.world / "calls").read_text().splitlines()
        except FileNotFoundError:
            return []
        return [row.split("\t") for row in rows]

    def asked(self) -> list[str]:
        return [call[1] for call in self.calls()]

    def send(self, *args: str) -> CliResult:
        return run_cli(["send", *args])

    def lists(self) -> list[Row]:
        found = [*self.box.glob("drop/*/list.json"), *self.box.glob("done/*/list.json")]
        rows = [cast(Row, json.loads(path.read_bytes())) for path in found]
        return sorted(rows, key=lambda row: str(row["batch"]))

    def kept(self) -> dict[str, bytes]:
        return files_under(self.box / "keep/.claude")

    def state(self) -> Row:
        return cast(Row, json.loads((self.root / sending.STATE_FILE).read_bytes()))


def make(env: Mapping[str, str], tmp_path: Path, patch: pytest.MonkeyPatch) -> Remote:
    """A machine with one good home, sending on, and a server that takes every batch
    in while the sender waits for its receipt."""
    remote = Remote(env, tmp_path)
    (remote.box / "drop").mkdir(parents=True)
    programs = remote.world / "bin"
    programs.mkdir()
    for name in ("rsync", "ssh"):
        text = (TESTS_ROOT / "drop_stand_in.py").read_text()
        (programs / name).write_text(f"#!{sys.executable}\n{text}")
        (programs / name).chmod(0o755)
    assert shutil.which("ssh", path=str(programs))
    patch.setenv("PATH", f"{programs}{os.pathsep}{env['PATH']}")
    patch.setenv("CCW_STAND_IN", str(remote.world))
    patch.setenv("PYTHONPATH", PLACE)
    for rel, data in GOOD.items():
        remote.write(rel, data)
    remote.configure()

    def pause(_seconds: float) -> None:
        remote.pauses += 1
        intake.take(remote.box)

    patch.setattr(sending, "pause", pause)

    def alert(_config: object, title: str, message: str) -> None:
        remote.alerts.append((title, message))

    patch.setattr(notify, "alert", alert)
    return remote


def when_asked(
    patch: pytest.MonkeyPatch, module: object, name: str, act: Callable[[], object]
) -> None:
    """Run `act` once, just before `module.name` is first called."""
    real = getattr(module, name)
    done: list[bool] = []

    def first(*args: object, **more: object) -> object:
        if not done:
            done.append(True)
            act()
        return real(*args, **more)

    patch.setattr(module, name, first)
