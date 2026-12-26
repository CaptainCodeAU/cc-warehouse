"""`ccw status` reads the sweep's own record instead of walking the archive (#8545).

Walking the whole archive for three figures took over 10 minutes over a network
share. The sweep already lists every folder, so it measures; status reports what
it measured, and when.
"""

import json
import os
from pathlib import Path

import pytest

from cc_warehouse import archive, filed, status
from cc_warehouse.config import load_config

UUID = "11111111-2222-3333-4444-555555555555"


def _setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("CCW_ROOT", str(tmp_path / "warehouse"))
    archive_root = tmp_path / "archive"
    archive_root.mkdir()
    conf = tmp_path / "xdg" / "cc-warehouse" / "config.toml"
    conf.parent.mkdir(parents=True)
    conf.write_text(f'archive_root = "{archive_root}"\n', encoding="utf-8")
    project = tmp_path / "home" / ".claude" / "projects" / "-tmp-demo"
    agents = project / UUID / "subagents"
    agents.mkdir(parents=True)
    (project / f"{UUID}.jsonl").write_text("{}\n", encoding="utf-8")
    for agent in ("aaa1", "bbb2"):
        (agents / f"agent-{agent}.jsonl").write_text("{}\n", encoding="utf-8")
    kept = archive_root / "demo" / f"20260101-000000+0000_{UUID}" / "subagents"
    (kept / "20260101-000000+0000_aaa1").mkdir(parents=True)
    return archive_root, project


def test_the_sweeps_record_counts_the_sub_agents_with_no_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path, monkeypatch)
    config = load_config()
    body = json.loads(status.write_coverage(config).read_text(encoding="utf-8"))
    assert body["subagents_uncaptured"] == 1  # bbb2; aaa1 has its folder
    read = status.read_coverage(config)
    assert read is not None and read.subagents == 1


def test_a_sub_agent_filed_as_an_orphan_counts_as_filed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive_root, _project = _setup(tmp_path, monkeypatch)
    orphan = archive_root / "_orphaned-subagents" / "demo" / "20260101-000000+0000_bbb2"
    orphan.mkdir(parents=True)
    assert status.uncaptured_gap(load_config()).subagents == 0  # #8576


def test_the_sweeps_note_answers_without_the_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive_root, _project = _setup(tmp_path, monkeypatch)
    config = load_config()
    note = filed.FiledSubagents(config.root, archive_root)
    for agent in ("aaa1", "bbb2"):
        copy = archive_root / "demo" / "s" / "subagents" / f"x_{agent}" / f"{agent}.jsonl"
        note.add(f"{agent:0<64}", copy, 1)
    config.root.mkdir(parents=True, exist_ok=True)
    note.save()

    def no_look(*_a: object) -> object:
        raise AssertionError("looked in the archive for a sub-agent the note names")

    monkeypatch.setattr(status, "_folders_by_session", no_look)
    assert status.uncaptured_gap(config).subagents == 0


def test_status_with_a_record_never_lists_the_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive_root, _project = _setup(tmp_path, monkeypatch)
    config = load_config()
    status.write_coverage(config)
    recorded = status.read_coverage(config)
    assert recorded is not None

    def no_walk(*_a: object, **_k: object) -> object:
        raise AssertionError("ccw status walked the archive")

    monkeypatch.setattr(archive, "walk_folders", no_walk)
    real_scandir = os.scandir

    def scandir(path: object = ".") -> object:
        assert not str(path).startswith(str(archive_root)), path
        return real_scandir(path)  # pyright: ignore[reportCallIssue, reportArgumentType, reportUnknownVariableType]

    monkeypatch.setattr(os, "scandir", scandir)
    text = status.status_text(config)
    line = next(x for x in text.splitlines() if x.startswith("Uncaptured:"))
    assert line.startswith("Uncaptured: 1 session(s) in ")
    assert "1 sub-agent(s) with no archive folder" in line
    for name in ("Uncaptured:", "Sidecars:", "Prompts:"):
        shown = next(x for x in text.splitlines() if x.startswith(name))
        assert f"(as of {recorded.at})" in shown


def test_a_record_from_an_older_sweep_says_what_it_did_not_measure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path, monkeypatch)
    config = load_config()
    path = status.write_coverage(config)
    body = json.loads(path.read_text(encoding="utf-8"))
    del body["subagents_uncaptured"]
    path.write_text(json.dumps(body), encoding="utf-8")
    assert "sub-agents not measured yet" in status.status_text(config)


def test_with_no_record_yet_status_still_answers_by_walking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path, monkeypatch)
    text = status.status_text(load_config())
    assert "Uncaptured: 1 session(s), 1 sub-agent(s)" in text
