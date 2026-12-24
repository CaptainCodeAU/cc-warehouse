"""Oracle tests: a workflow run's journal lives with its session (#13052).

Claude Code writes `<uuid>/subagents/workflows/<run>/journal.jsonl`, and since December
2026 its result lines carry the session's id. Each one was captured as a session, in a
project named after the run, and was missing from the session's own folder.
"""

import json
from pathlib import Path

import pytest

from conftest import (
    basic_session,
    catalog_rows,
    mark_archive,
    run_cli,
    subagent_meta,
    subagent_session,
    warehouse_root,
    write_transcript,
)

UUID = "a3111111-1111-4111-8111-111111111111"
RUN = "wf_ba5e6efc-188"
JOURNAL = b"".join(
    json.dumps(line).encode() + b"\n"
    for line in (
        {"type": "launched", "inputSha256": "aa"},
        {"type": "result", "agentId": "a1", "sessionId": UUID, "text": "ok"},
    )
)


def configure(env: dict[str, str], root: Path, extra: str = "") -> None:
    cfg = Path(env["HOME"]) / ".config" / "cc-warehouse"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "config.toml").write_text(
        f'root = "{warehouse_root(env)}"\narchive_timezone = "Australia/Melbourne"\n'
        f'archive_root = "{root}"\n{extra}',
        encoding="utf-8",
    )
    env["XDG_CONFIG_HOME"] = str(cfg.parent)
    mark_archive(root, "Australia/Melbourne")


def plant(env: dict[str, str], journal: bytes = JOURNAL) -> Path:
    transcript = write_transcript(env, basic_session(session_id=UUID), session_id=UUID)
    run = transcript.parent / UUID / "subagents" / "workflows" / RUN
    run.mkdir(parents=True, exist_ok=True)
    (run / "journal.jsonl").write_bytes(journal)
    (run / "agent-sub1.jsonl").write_bytes(subagent_session(agent_id="sub1", parent_uuid=UUID))
    (run / "agent-sub1.meta.json").write_bytes(subagent_meta())
    return run


def folder(root: Path) -> Path:
    return next(p for p in root.glob(f"*/*_{UUID}") if p.is_dir())


def test_a_journal_is_filed_with_its_session_and_is_no_session(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    root = tmp_path / "archive"
    configure(ccw_env, root)
    plant(ccw_env)
    assert run_cli(["sweep"]).code == 0
    filed = folder(root) / "workflows" / RUN / "journal.jsonl"
    assert filed.read_bytes() == JOURNAL
    rows = catalog_rows(ccw_env, "SELECT hash FROM session")
    assert len(rows) == 1, "the session, and nothing for its journal"
    assert not list(root.glob("wf_*"))
    assert not [p for p in (folder(root) / "workflows").rglob("*sub1*")], "carried as a sub-agent"
    manifest = json.loads((folder(root) / "manifest.json").read_bytes())
    assert [r["name"] for r in manifest["workflows"]] == [f"{RUN}/journal.jsonl"]
    assert run_cli(["archive", "--to", str(root), "--verify"]).code == 0


def test_a_journal_that_grew_keeps_both_copies_and_verifies(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    root = tmp_path / "archive"
    configure(ccw_env, root)
    plant(ccw_env)
    assert run_cli(["sweep"]).code == 0
    grown = JOURNAL + b'{"type": "result", "agentId": "a2"}\n'
    plant(ccw_env, grown)
    assert run_cli(["sweep"]).code == 0
    held = {p.read_bytes() for p in (folder(root) / "workflows" / RUN).iterdir()}
    assert held == {JOURNAL, grown}
    assert run_cli(["archive", "--to", str(root), "--verify"]).code == 0


@pytest.mark.parametrize("case", ["side files off", "packed transcript"])
def test_a_journal_nobody_would_file_is_still_captured(
    ccw_env: dict[str, str], tmp_path: Path, case: str
) -> None:
    """R5: leaving it out is allowed only where another pass keeps it."""
    root = tmp_path / "archive"
    configure(ccw_env, root, "archive_tool_results = false\n" if case == "side files off" else "")
    run = plant(ccw_env)
    if case == "packed transcript":
        session = run.parents[2]
        transcript = session.with_name(f"{UUID}.jsonl")
        transcript.rename(session.with_name(f"{UUID}.jsonl.zst"))
    assert run_cli(["sweep"]).code == 0
    assert any(p.read_bytes() == JOURNAL for p in root.rglob("*.jsonl"))
