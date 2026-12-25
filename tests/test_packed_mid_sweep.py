"""Oracle tests: a transcript packed while a sweep is on its way to it is no failure.

25 Dec 2026: a packer moved 1,030 proven transcripts to `.jsonl.zst` after a sweep had
listed them, and each one was reported as a failed item.
"""

from pathlib import Path

import pytest

from cc_warehouse import sweep
from cc_warehouse.config import load_config
from cc_warehouse.reports import BatchReport, ItemOutcome
from conftest import basic_session, mark_archive, subagent_session, warehouse_root, write_transcript

UUID = "a3111111-1111-4111-8111-111111111111"


def sweep_with_files_moved_after_the_listing(
    env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, packed: bool
) -> BatchReport:
    root = tmp_path / "archive"
    cfg = Path(env["HOME"]) / ".config" / "cc-warehouse"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "config.toml").write_text(
        f'root = "{warehouse_root(env)}"\narchive_timezone = "UTC"\narchive_root = "{root}"\n',
        encoding="utf-8",
    )
    mark_archive(root, "UTC")
    session = write_transcript(env, basic_session(session_id=UUID), session_id=UUID)
    agent = session.parent / UUID / "subagents" / "agent-sub1.jsonl"
    agent.parent.mkdir(parents=True)
    agent.write_bytes(subagent_session(agent_id="sub1", parent_uuid=UUID))
    walk = sweep._walk_source  # pyright: ignore[reportPrivateUsage]

    def walk_then_move(*args: object, **kwargs: object) -> tuple[list[Path], list[ItemOutcome]]:
        listed = walk(*args, **kwargs)  # type: ignore[arg-type]
        for path in listed[0]:
            suffix = ".zst" if packed else ".elsewhere"
            path.rename(path.with_name(f"{path.name}{suffix}"))
        return listed

    monkeypatch.setattr(sweep, "_walk_source", walk_then_move)
    return sweep.sweep(load_config())


def test_a_file_packed_after_the_listing_is_not_a_failure(
    ccw_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = sweep_with_files_moved_after_the_listing(
        ccw_env, tmp_path, monkeypatch, packed=True
    )
    assert report.failures == ()
    names = {o.item: o.action for o in report.outcomes}
    assert names[f"{UUID}.jsonl"] == names["agent-sub1.jsonl"] == sweep.PACKED


def test_a_file_that_is_simply_gone_is_still_a_failure(
    ccw_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = sweep_with_files_moved_after_the_listing(
        ccw_env, tmp_path, monkeypatch, packed=False
    )
    assert {o.item for o in report.failures} >= {f"{UUID}.jsonl", "agent-sub1.jsonl"}
