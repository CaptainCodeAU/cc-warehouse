"""`ccw render --session` on a version that is not current says so (#8579)."""

import sqlite3
from pathlib import Path

from cc_warehouse.config import load_config
from conftest import entry, jsonl, mark_archive, run_cli, warehouse_root, write_transcript

UUID = "aaaaaaaa-1111-4222-8333-444444444444"
CWD = "/home/alice/projects/widget"
STAMP = "2026-01-05T10:00:00.000Z"


def _lines(*said: str) -> bytes:
    return jsonl(*(entry("user", text, STAMP, session_id=UUID, cwd=CWD) for text in said))


def test_two_versions_with_one_last_time_render_the_larger_and_name_it(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    archive_root = tmp_path / "archive"
    cfg = Path(ccw_env["HOME"]) / ".config" / "cc-warehouse"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "config.toml").write_text(
        f'root = "{warehouse_root(ccw_env)}"\narchive_root = "{archive_root}"\n'
        'archive_timezone = "UTC"\nkeep_objects = false\n',
        encoding="utf-8",
    )
    mark_archive(archive_root, "UTC")
    for said in (("one",), ("one", "two")):
        write_transcript(ccw_env, _lines(*said), name=f"{UUID}.jsonl")
        assert run_cli(["sweep"]).code == 0
    with sqlite3.connect(load_config().root / "catalog.sqlite") as conn:
        small, large = (
            row[0] for row in conn.execute("SELECT short FROM session ORDER BY size_bytes")
        )

    old = run_cli(["render", "--session", f"s:{small}"])
    assert old.code == 0
    assert "nothing written" in old.err
    assert f"s:{large}" in old.err

    [page] = archive_root.glob(f"*/*{UUID}/transcript.md")
    page.unlink()
    current = run_cli(["render", "--session", f"s:{large}"])
    assert current.code == 0
    assert "nothing written" not in current.err
    assert "two" in page.read_text(encoding="utf-8")
