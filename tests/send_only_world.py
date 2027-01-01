"""A made-up machine that only sends, for the tests of `send_only` (#11540, stage 3)."""

import json
import os
from collections.abc import Mapping
from pathlib import Path

import pytest
import remote_world
from remote_world import Remote

from cc_warehouse import send, sending
from conftest import entry, jsonl, mark_archive

HOUR = 3600.0
UUIDS = [f"{digit * 8}-1111-4111-8111-{digit * 12}" for digit in "123456"]
ASK = '[ask]\nto = "ask@box.example"\nkey = "/keys/ask"\n'


class Clock:
    def __init__(self, patch: pytest.MonkeyPatch) -> None:
        self.at = send.now()
        patch.setattr(send, "now", lambda: self.at)

    def later(self, hours: float) -> None:
        self.at += hours * HOUR


def talk(uuid: str) -> bytes:
    return jsonl(
        entry("user", f"Hello from {uuid[:4]}", "2026-01-05T10:00:00.000Z", session_id=uuid),
        entry(
            "assistant",
            [{"type": "text", "text": "Hello back."}],
            "2026-01-05T10:00:05.000Z",
            session_id=uuid,
        ),
    )


class SendOnly:
    """`remote` is the machine and the stand-in server; `old` is its own old archive."""

    def __init__(self, remote: Remote, tmp_path: Path) -> None:
        self.remote = remote
        self.old = mark_archive(tmp_path / "old-archive")
        self.view = tmp_path / "view"

    def configure(
        self, *, only: str = "send_only = true", ask: str = ASK, view: bool = False, top: str = ""
    ) -> None:
        if view:
            ask += f'view = "{self.view}"\n'
        self.remote.configure(
            extra=ask, top=f'{only}\narchive_root = "{self.old}"\nkeep_objects = false\n{top}'
        )

    def session(self, uuid: str, at: float | None = None) -> Path:
        path = self.remote.write(f"projects/-home-alice-widget/{uuid}.jsonl", talk(uuid))
        if at is not None:
            os.utime(path, (at, at))
        return path

    def hook(self) -> None:
        """A capture hook in settings.json, as a working machine has."""
        rows = {"SessionEnd": [{"hooks": [{"type": "command", "command": "ccw hook"}]}]}
        self.remote.write("settings.json", json.dumps({"hooks": rows}).encode())

    def files(self) -> dict[str, bytes]:
        return {
            str(path.relative_to(self.old)): path.read_bytes()
            for path in sorted(self.old.rglob("*"))
            if path.is_file()
        }

    def catalog(self) -> bytes | None:
        path = self.remote.root / "catalog.sqlite"
        return path.read_bytes() if path.exists() else None


def make(env: Mapping[str, str], tmp_path: Path, patch: pytest.MonkeyPatch) -> SendOnly:
    patch.setattr(sending, "GATHER_SECONDS", 0.0)
    world = SendOnly(remote_world.make(env, tmp_path, patch), tmp_path)
    world.configure()
    return world
