"""Oracle tests: a session that changed project has two archive folders, and both
stay true (#13256, 26 Dec 2026).

The server's full check named 3 problems in one real session: side files had
reached the folder under its first project after that folder's last render, and
no build ever looked at a folder that was not the session's newest version.
"""

import json
from pathlib import Path

from cc_warehouse import archive
from conftest import (
    basic_session,
    entry,
    jsonl,
    mark_archive,
    run_cli,
    subagent_session,
    warehouse_root,
    write_transcript,
)

ZONE = "Australia/Melbourne"
MOVED = "d3111111-2222-3333-4444-555555555561"
AGENT = "a94d30c1d877f964d"
OLD_CWD = "/home/alice/projects/widget"
NEW_CWD = "/home/alice/projects/gadget"


def moved_session(env: dict[str, str], tmp_path: Path) -> tuple[Path, Path]:
    """One session captured in widget, then again, longer, from gadget. Returns
    its (older, newer) archive folders."""
    target = tmp_path / "archive"
    cfg = Path(env["HOME"]) / ".config" / "cc-warehouse"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "config.toml").write_text(
        f'root = "{warehouse_root(env)}"\narchive_timezone = "{ZONE}"\n'
        f'archive_root = "{target}"\nkeep_objects = false\n',
        encoding="utf-8",
    )
    mark_archive(target, ZONE)
    write_transcript(env, basic_session(cwd=OLD_CWD, session_id=MOVED), session_id=MOVED)
    assert run_cli(["sweep"]).code == 0
    later = jsonl(
        entry(
            "user", "And now the gadget, please", "2026-01-05T11:00:00.000Z",
            session_id=MOVED, cwd=NEW_CWD,
        )
    )
    write_transcript(
        env, basic_session(cwd=NEW_CWD, session_id=MOVED) + later, session_id=MOVED
    )
    assert run_cli(["sweep"]).code == 0
    folders = {p.parent.name: p for p in target.glob(f"*/*_{MOVED}")}
    assert len(folders) == 2, f"control failed: the session did not move: {folders}"
    older = next(p for label, p in folders.items() if "widget" in label)
    newer = next(p for label, p in folders.items() if "gadget" in label)
    return older, newer


def problems(folder: Path) -> list[str]:
    return [p.problem for p in archive.verify_folder(folder, ZONE)]


def test_a_build_refreshes_the_folder_the_session_moved_on_from(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    older, newer = moved_session(ccw_env, tmp_path)
    transcript = (older / f"{MOVED}.jsonl").read_bytes()
    archive.write_prompts(older, b'{"display":"late prompt"}\n')
    assert problems(older), "control failed: the late file is not seen as a problem"

    assert run_cli(["build"]).code == 0

    assert problems(older) == []
    assert problems(newer) == []
    assert json.loads((older / "manifest.json").read_bytes())["prompts"]["present"] is True
    # Rendered from its own transcript, never from the newer version's.
    assert (older / f"{MOVED}.jsonl").read_bytes() == transcript
    assert "now the gadget" not in (older / "transcript.md").read_text(encoding="utf-8")


def test_a_build_leaves_a_true_older_folder_untouched(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    older, _newer = moved_session(ccw_env, tmp_path)
    assert run_cli(["build"]).code == 0
    before = {p: p.stat().st_mtime_ns for p in older.iterdir()}
    assert run_cli(["build"]).code == 0
    assert {p: p.stat().st_mtime_ns for p in older.iterdir()} == before


def test_a_missing_older_folder_is_not_made_again(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    older, _newer = moved_session(ccw_env, tmp_path)
    older.rename(tmp_path / "elsewhere")
    assert run_cli(["build"]).code == 0
    assert not older.exists()


def test_a_sweep_files_a_new_subagent_in_the_current_folder(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    older, newer = moved_session(ccw_env, tmp_path)
    sub = (
        Path(ccw_env["HOME"]) / ".claude" / "projects" / "-home-alice-projects-widget"
        / MOVED / "subagents"
    )
    sub.mkdir(parents=True)
    (sub / f"agent-{AGENT}.jsonl").write_bytes(
        subagent_session(agent_id=AGENT, parent_uuid=MOVED)
    )
    assert run_cli(["sweep"]).code == 0
    assert list(newer.rglob(f"{AGENT}.jsonl"))
    assert not list(older.rglob(f"{AGENT}.jsonl"))
    assert problems(newer) == []
    assert problems(older) == []
