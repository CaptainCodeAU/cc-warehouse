"""Oracle tests: three edges of what sits beside a transcript.

  #10256  `ccw import` never reads `subagents/model-calls/` as a sub-agent, as the
          hook and the sweep already do not (DESIGN 15, 2026-12-09 item 8);
  #10257  a session with a side folder in 2 project folders keeps one steady copy of
          each file ccw rewrites in place (item 9);
  #11539  a transcript packed to `<id>.jsonl.zst` is still a transcript: its side
          folder is no stray, and the doctor line stays short.
"""

import json
import os
from pathlib import Path

import pytest
from test_project_memory_skip import ENCODED, UUID_A, configure, projects, put, session

from cc_warehouse import sidecars, status, sweep
from conftest import run_cli, write_transcript

OTHER = "-home-alice-projects-gadget"
TITLE = "custom-title.json"
PRECOMPACT = "precompact.json"
ERROR = "auto-mode-classifier-error.txt"


# ---------------------------------------------------------------------------
# #10256
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("dry", [True, False])
def test_import_never_reads_model_calls(
    dry: bool, ccw_env: dict[str, str], tmp_path: Path
) -> None:
    configure(ccw_env, tmp_path / "archive", keep_objects=False)
    calls = tmp_path / "old" / "p" / UUID_A / "subagents" / "model-calls"
    calls.mkdir(parents=True)
    line = {"type": "user", "agentId": "model-calls", "sessionId": UUID_A}
    (calls / "calls.jsonl").write_text(json.dumps(line) + "\n", encoding="utf-8")
    (tmp_path / "old" / "p" / f"{UUID_A}.jsonl").write_bytes(session(UUID_A))
    argv = ["import", "--from", str(tmp_path / "old"), *(["--dry-run"] if dry else [])]
    result = run_cli(argv)
    assert result.code == 0, result.err
    assert "calls.jsonl" not in result.out + result.err
    assert "model-calls" in result.out + result.err, "the skipped folder is not reported (F6)"


# ---------------------------------------------------------------------------
# #10257
# ---------------------------------------------------------------------------


def two_homes(env: dict[str, str], *, stranded: bool) -> None:
    """One session with a side folder in 2 project folders; the second folder's
    files are the newer ones. `stranded`: only the first holds a transcript."""
    write_transcript(env, session(UUID_A), session_id=UUID_A)
    if not stranded:
        put(env, f"{OTHER}/{UUID_A}.jsonl", session(UUID_A))
    for encoded, word, when in ((ENCODED, "old", 1_000_000), (OTHER, "new", 2_000_000)):
        for name in (TITLE, PRECOMPACT, ERROR):
            path = put(env, f"{encoded}/{UUID_A}/{name}", json.dumps({"is": word}).encode())
            os.utime(path, (when, when))


@pytest.mark.parametrize("stranded", [False, True])
def test_two_source_folders_give_one_steady_copy(
    stranded: bool, ccw_env: dict[str, str], tmp_path: Path
) -> None:
    root = tmp_path / "archive"
    configure(ccw_env, root, keep_objects=False)
    two_homes(ccw_env, stranded=stranded)
    assert run_cli(["sweep", "--quiet"]).code == 0
    folders = list(root.glob(f"*/*{UUID_A}"))
    assert folders
    for folder in folders:
        for name in (TITLE, PRECOMPACT, ERROR):
            assert json.loads((folder / name).read_text()) == {"is": "new"}, (folder, name)
        kept = {p.read_text() for p in (folder / "precompact-history").iterdir()}
        assert kept == {'{"is": "old"}', '{"is": "new"}'}, "a version was lost"
    before = {p: (p.stat().st_mtime_ns, p.read_bytes()) for f in folders for p in f.glob("*.*")}
    assert run_cli(["sweep", "--quiet"]).code == 0
    after = {p: (p.stat().st_mtime_ns, p.read_bytes()) for f in folders for p in f.glob("*.*")}
    assert after == before


def test_two_source_folders_give_one_steady_notice(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    root = tmp_path / "archive"
    configure(ccw_env, root, keep_objects=False)
    write_transcript(ccw_env, session(UUID_A), session_id=UUID_A)
    put(ccw_env, f"{OTHER}/{UUID_A}.jsonl", session(UUID_A))
    put(ccw_env, f"{ENCODED}/{UUID_A}/zzz-one", b"1")
    put(ccw_env, f"{OTHER}/{UUID_A}/zzz-two", b"2")
    assert run_cli(["sweep", "--quiet"]).code == 0
    notices = list(root.glob("*/*/sidecars.json"))
    assert notices
    for notice in notices:
        assert json.loads(notice.read_text())["unarchived"] == ["zzz-one", "zzz-two"]
    before = [p.stat().st_mtime_ns for p in notices]
    assert run_cli(["sweep", "--quiet"]).code == 0
    assert [p.stat().st_mtime_ns for p in notices] == before


# ---------------------------------------------------------------------------
# #11539
# ---------------------------------------------------------------------------


def test_the_side_folder_of_a_packed_session_is_no_stray(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    config = configure(ccw_env, tmp_path / "archive", keep_objects=False)
    put(ccw_env, f"{ENCODED}/{UUID_A}.jsonl.zst", b"packed")
    put(ccw_env, f"{ENCODED}/{UUID_A}/tool-results/out.txt", b"output\n")
    gone = "a5911111-2222-3333-4444-5555555555aa"
    put(ccw_env, f"{ENCODED}/{gone}/tool-results/out.txt", b"output\n")
    project = projects(ccw_env) / ENCODED
    assert [p.name for p in sidecars.stranded_dirs(project)] == [gone]
    assert sidecars.scan_project_dir(project) == ()
    planned = [o.item for o in sweep.plan(config, projects(ccw_env)).outcomes]
    assert gone in planned and UUID_A not in planned


def test_a_packed_sub_agent_raises_no_notice() -> None:
    assert sidecars.subagent_child_is_known("agent-a1b2c3.jsonl.zst")
    assert not sidecars.subagent_child_is_known("agent-a1b2c3.zst")


def test_the_sidecars_line_names_a_few_and_counts_the_rest() -> None:
    names = tuple(f"stray-{i:04}.bin" for i in range(3000))
    line = status.sidecar_line(status.SidecarGap(0, 0, None, names, None))
    assert line.endswith("project-level: " + ", ".join(names[:5]) + " and 2995 more")
    few = status.sidecar_line(status.SidecarGap(0, 0, None, names[:5], None))
    assert few.endswith(names[4])
