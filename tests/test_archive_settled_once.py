"""Oracle tests: the weekly rebuild settles each folder once (#11481).

Every version of a session is a catalog row, and all of them name one folder. With the
vault retired an old version has no bytes of its own, so its row re-read the whole
session from the folder it had already checked.
"""

import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest

from cc_warehouse import archive
from cc_warehouse.config import Config, load_config
from conftest import (
    basic_session,
    claude_projects,
    entry,
    jsonl,
    mark_archive,
    record_opens,
    run_cli,
    subagent_meta,
    subagent_session,
    warehouse_root,
    write_transcript,
)

UUID = "a3111111-1111-4111-8111-111111111111"
SHORT = basic_session(session_id=UUID)
LONG = SHORT + jsonl(entry("user", "and more", "2026-05-07T03:59:00.000Z", session_id=UUID))


class Rig:
    def __init__(self, env: dict[str, str], root: Path) -> None:
        self.env, self.root = env, root
        cfg = Path(env["HOME"]) / ".config" / "cc-warehouse"
        cfg.mkdir(parents=True, exist_ok=True)
        (cfg / "config.toml").write_text(
            f'root = "{warehouse_root(env)}"\narchive_timezone = "Australia/Melbourne"\n'
            f'archive_root = "{root}"\nkeep_objects = false\n',
            encoding="utf-8",
        )
        env["XDG_CONFIG_HOME"] = str(cfg.parent)
        mark_archive(root, "Australia/Melbourne")
        self.config: Config = load_config(xdg_config_home=cfg.parent, env=env)

    def store(self, data: bytes) -> Path:
        path = write_transcript(self.env, data, session_id=UUID)
        assert run_cli(["sweep"]).code == 0
        return path

    def archive(self, *flags: str) -> str:
        result = run_cli(["archive", "--to", str(self.root), *flags])
        assert result.code == 0, result.err
        return result.out

    def jsonl(self) -> Path:
        return next(p for p in self.root.rglob(f"{UUID}.jsonl"))


@pytest.fixture
def rig(ccw_env: dict[str, str], tmp_path: Path) -> Rig:
    made = Rig(ccw_env, tmp_path / "archive")
    made.store(SHORT)
    made.store(LONG)
    return made


def test_an_old_version_does_not_read_the_session_again(rig: Rig) -> None:
    with record_opens(rig.root) as opened:
        out = rig.archive()
    assert str(rig.jsonl()) not in opened
    assert "0 folders written" in out
    assert "2 unchanged" in out, "both rows are still counted (R10)"


def test_a_folder_that_lost_a_page_is_still_put_right(rig: Rig) -> None:
    page = rig.jsonl().parent / "transcript.md"
    whole = page.read_bytes()
    page.unlink()
    assert "1 folders written" in rig.archive()
    assert page.read_bytes() == whole


def test_a_folder_only_old_rows_can_name_is_still_settled(rig: Rig) -> None:
    """The folder went back to the older copy: no row's hash is current until one
    of the waiting rows renders it from its own JSONL."""
    folder = rig.jsonl().parent
    rig.jsonl().write_bytes(SHORT)
    (folder / "transcript.md").unlink()
    assert " 0 failed" in rig.archive()
    assert (folder / "transcript.md").exists()


def test_rebuild_still_renders_the_folder(rig: Rig) -> None:
    assert "1 folders written" in rig.archive("--rebuild")


def _with_a_subagent(rig: Rig) -> Path:
    agents = next(claude_projects(rig.env).rglob(f"{UUID}.jsonl")).parent / UUID / "subagents"
    agents.mkdir(parents=True)
    (agents / "agent-sub1.jsonl").write_bytes(subagent_session(agent_id="sub1", parent_uuid=UUID))
    (agents / "agent-sub1.meta.json").write_bytes(subagent_meta())
    assert run_cli(["sweep"]).code == 0
    return next(rig.jsonl().parent.rglob("*sub1*.jsonl"))


def test_marked_does_not_rehash_the_subagents_of_an_unmarked_folder(rig: Rig) -> None:
    copy = str(_with_a_subagent(rig))
    rig.archive()  # the manifest now lists the sub-agent
    # Age the sweep's own marks past the margin, as real nights do.
    archive.mark_checked(warehouse_root(rig.env), datetime.now(UTC) + archive.DIRTY_MARGIN * 3)
    with record_opens(rig.root) as opened:
        rig.archive("--marked")
    assert copy not in opened
    with record_opens(rig.root) as opened:
        rig.archive()
    assert copy in opened, "the control: without the flag every sub-agent is hashed"


def test_marked_still_checks_a_folder_a_writer_just_marked(rig: Rig) -> None:
    copy = str(_with_a_subagent(rig))
    with record_opens(rig.root) as opened:
        rig.archive("--marked")
    assert copy in opened


def test_marked_with_no_recorded_check_is_the_full_check(rig: Rig) -> None:
    copy = str(_with_a_subagent(rig))
    (warehouse_root(rig.env) / archive.CHECKED_FILE).unlink()
    with record_opens(rig.root) as opened:
        rig.archive("--marked")
    assert copy in opened


def test_marked_on_another_target_is_the_full_check(rig: Rig, tmp_path: Path) -> None:
    """The marks belong to the configured archive; another tree has none."""
    copy = _with_a_subagent(rig)
    other = tmp_path / "other"
    shutil.copytree(rig.root, other)
    with record_opens(other) as opened:
        assert run_cli(["archive", "--to", str(other), "--marked"]).code == 0
    assert str(other / copy.relative_to(rig.root)) in opened
