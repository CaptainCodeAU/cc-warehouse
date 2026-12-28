"""Oracle tests: `ccw render --session` when a newer copy arrives after its lookup (#1673).

The twin of `test_build_stale_heads.py`, for the one-session render the hook starts: a
capture between the lookup and the read made a false error alert with no vault, and with
one, a `replace_refused` line in the manifest about a refusal nobody meant.
"""

import json
from pathlib import Path

import pytest
from test_build_stale_heads import (
    _capture,  # pyright: ignore[reportPrivateUsage]
    _configure,  # pyright: ignore[reportPrivateUsage]
    _v1,  # pyright: ignore[reportPrivateUsage]
    _v2,  # pyright: ignore[reportPrivateUsage]
)

from cc_warehouse import archive, notify
from conftest import run_cli


@pytest.mark.parametrize("keep_objects", [False, True])
def test_a_copy_replaced_after_the_lookup_is_left_alone(
    ccw_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, keep_objects: bool
) -> None:
    root = tmp_path / "archive"
    root.mkdir()
    config = _configure(ccw_env, root, keep_objects=keep_objects, keep_projections=False)
    old = _capture(ccw_env, config, _v1())
    assert run_cli(["render", "--session", f"s:{old}"]).code == 0
    told: list[object] = []

    def report(*args: object) -> None:
        told.append(args)

    monkeypatch.setattr(notify, "report", report)
    real = archive.require_root
    newer: list[str] = []

    def racing(*args: object, **kwargs: object) -> object:
        """Once, after the lookup and before the read: a newer copy, and its own render."""
        if not newer:
            newer.append("")
            newer[0] = _capture(ccw_env, config, _v2())
            assert run_cli(["render", "--session", f"s:{newer[0]}"]).code == 0
            told.clear()
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(archive, "require_root", racing)
    result = run_cli(["render", "--session", f"s:{old}"])
    assert newer[0] not in ("", old)
    assert (result.code, told) == (0, [])
    assert f"s:{newer[0]} is" in result.err
    (manifest,) = root.rglob("manifest.json")
    assert "replace_refused" not in json.loads(manifest.read_text(encoding="utf-8"))
    (kept,) = manifest.parent.glob("*.jsonl")
    assert kept.read_bytes() == _v2()
