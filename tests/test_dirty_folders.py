"""Oracle tests: the post-sweep build re-hashes only folders a writer changed.

THE COST THIS CLOSES (measured 29 Nov 2026, cc-warehouse #8701). After a sweep
that stored anything, `build.build` ran `archive.folder_is_current` on every
head, and that check re-read and sha256'd every sub-agent JSONL and every
companion file in every folder (5.9 GB of sub-agents and ~49k companion files
on the operator's archive) only to prove nothing had changed. On the share over
Wi-Fi that was 301 to 848 ms a folder, 3 to 8 hours a night.

THE DESIGN (Gavin, cc-warehouse a07bfcf0 Q1: A; the starter's 5 conditions):

- Every writer that adds or changes a folder's sub-agents, companions, prompts
  or title drops a marker for that folder (`archive.mark_dirty`), under
  `<archive>/_not-sessions/dirty-folders/<day>/`. Markers are never deleted
  (R4): a build records the time it STARTED, and a marker counts when it is
  newer than the last recorded check, minus a margin. So a mark the hook makes
  while a build runs is newer than that build's start, and survives it.
- The sweep-triggered build re-hashes a folder's contents only when it is
  marked. Every other folder gets the cheap check, which still compares the
  transcript's source hash, the render options and the renderer version.
- ANY doubt runs the full check on every head, as before: no recorded check
  (the first run after the upgrade), an unreadable or malformed marker, or a
  mark that failed and was logged to capture.jsonl since the last check.

Contract: R1 (content hash decides identity; no size or mtime proxy is added
here), R2 (every marker is tmp + os.replace), R4 (nothing is deleted), R5 (any
doubt rebuilds), F6/F7 (a failed mark is logged, never swallowed).
"""

import inspect
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from cc_warehouse import archive, build, store
from cc_warehouse.render import RenderOptions
from conftest import (
    basic_session,
    mark_archive,
    record_opens,
    run_cli,
    subagent_meta,
    subagent_session,
    warehouse_root,
    write_transcript,
)

ZONE = "Australia/Melbourne"
OPTS = RenderOptions()
AGENT = "a94d30c1d877f964d"
AGENT_2 = "b94d30c1d877f9642"
PARENT = "d3111111-2222-3333-4444-555555555551"
OTHER = "d3111111-2222-3333-4444-555555555552"
ENCODED = "-home-alice-projects-widget"


def configure(env: dict[str, str], archive_root: Path) -> None:
    cfg = Path(env["HOME"]) / ".config" / "cc-warehouse"
    cfg.mkdir(parents=True, exist_ok=True)
    lines = [
        f'root = "{warehouse_root(env)}"',
        f'archive_timezone = "{ZONE}"',
        f'archive_root = "{archive_root}"',
    ]
    (cfg / "config.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    mark_archive(archive_root, ZONE)


def plant_parent(env: dict[str, str], agent: str = AGENT) -> None:
    write_transcript(
        env, basic_session(session_id=PARENT), session_id=PARENT, name=f"{PARENT}.jsonl"
    )
    sub = Path(env["HOME"]) / ".claude" / "projects" / ENCODED / PARENT / "subagents"
    sub.mkdir(parents=True, exist_ok=True)
    (sub / f"agent-{agent}.jsonl").write_bytes(
        subagent_session(agent_id=agent, parent_uuid=PARENT)
    )
    (sub / f"agent-{agent}.meta.json").write_bytes(subagent_meta())


def plant_other(env: dict[str, str]) -> None:
    write_transcript(
        env, basic_session(session_id=OTHER), session_id=OTHER, name=f"{OTHER}.jsonl"
    )


def parent_folder(archive_root: Path) -> Path:
    found = [p for p in archive_root.glob(f"*/*_{PARENT}") if p.is_dir()]
    assert len(found) == 1, found
    return found[0]


def archived_subagent_jsonl(archive_root: Path) -> list[str]:
    return [str(p) for p in parent_folder(archive_root).rglob(f"{AGENT}.jsonl")]


def proven_root(tmp_path: Path) -> Path:
    root = tmp_path / "archive"
    root.mkdir()
    mark_archive(root, ZONE)
    assert archive.root_problem(root, ZONE, warehouse_root=None) is None
    return root


def session_dir(root: Path) -> Path:
    folder = root / "widget" / f"20260801-100000+1000_{PARENT}"
    folder.mkdir(parents=True)
    return folder


def marker_files(root: Path) -> list[Path]:
    base = root / archive.NOT_SESSIONS_LABEL / archive.DIRTY_DIR
    return sorted(p for p in base.rglob("*.json")) if base.is_dir() else []


# ---------------------------------------------------------------------------
# The marker itself
# ---------------------------------------------------------------------------


def test_a_mark_names_the_folder_relative_to_its_archive_root(tmp_path: Path) -> None:
    root = proven_root(tmp_path)
    folder = session_dir(root)
    archive.mark_dirty(folder)
    files = marker_files(root)
    assert len(files) == 1
    record = json.loads(files[0].read_text(encoding="utf-8"))
    assert record["folder"] == folder.relative_to(root).as_posix()
    assert datetime.fromisoformat(record["at"]).tzinfo is not None


def test_marking_one_folder_twice_keeps_one_marker(tmp_path: Path) -> None:
    root = proven_root(tmp_path)
    folder = session_dir(root)
    archive.mark_dirty(folder)
    archive.mark_dirty(folder)
    assert len(marker_files(root)) == 1


def test_the_marker_folder_is_not_read_as_a_session(tmp_path: Path) -> None:
    root = proven_root(tmp_path)
    folder = session_dir(root)
    archive.mark_dirty(folder)
    assert list(archive.walk_folders(root)) == [folder]


def test_archive_verify_does_not_report_the_markers_as_a_problem(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    target = tmp_path / "archive"
    configure(ccw_env, target)
    plant_parent(ccw_env)
    assert run_cli(["sweep"]).code == 0
    assert marker_files(target), "control failed: the sweep made no marker"
    result = run_cli(["archive", "--to", str(target), "--verify"])
    assert result.code == 0, result.out + result.err


# ---------------------------------------------------------------------------
# Condition 4: the fence. Every writer of folder contents marks its folder.
# ---------------------------------------------------------------------------


def _write_subagent(folder: Path, root: Path) -> None:
    archive.write_subagent(
        root, "widget", subagent_session(agent_id=AGENT, parent_uuid=PARENT), ZONE,
        meta=subagent_meta(),
    )


def _write_companion_file(folder: Path, root: Path) -> None:
    archive.write_companion_file(folder, archive.TODOS_DIR, Path("t.json"), b"[]")


def _copy_companion_dir(folder: Path, root: Path) -> None:
    source = root.parent / "src-tool-results"
    source.mkdir()
    (source / "a.txt").write_bytes(b"tool output")
    archive.copy_companion_dir(folder, "tool-results", source)


def _copy_workflow_files(folder: Path, root: Path) -> None:
    source = root.parent / "src-workflows"
    (source / "wf_1").mkdir(parents=True)
    (source / "wf_1" / "journal.jsonl").write_bytes(b"{}\n")
    archive.copy_workflow_files(folder, source)


def _write_prompts(folder: Path, root: Path) -> None:
    archive.write_prompts(folder, b'{"display": "hi"}\n')


def _write_custom_title(folder: Path, root: Path) -> None:
    archive.write_custom_title(folder, b'{"title": "x"}\n')


WRITER_CASES = {
    "write_subagent": _write_subagent,
    "write_companion_file": _write_companion_file,
    "copy_companion_dir": _copy_companion_dir,
    "copy_workflow_files": _copy_workflow_files,
    "write_prompts": _write_prompts,
    "write_custom_title": _write_custom_title,
}


def test_every_folder_content_writer_has_a_marking_case_here() -> None:
    assert set(WRITER_CASES) == set(archive.FOLDER_CONTENT_WRITERS)


def test_every_public_archive_writer_is_classified() -> None:
    """A NEW `write_*` or `copy_*` in archive.py fails here until someone decides
    whether it changes what `folder_is_current` re-hashes. The same fence shape
    `SIDECAR_ARCHIVED_ACTIONS` lacked and the red team had to point out."""
    public = {
        name
        for name, obj in vars(archive).items()
        if inspect.isfunction(obj)
        and obj.__module__ == archive.__name__
        and (name.startswith("write_") or name.startswith("copy_"))
    }
    classified = archive.FOLDER_CONTENT_WRITERS | archive.NOT_FOLDER_CONTENT_WRITERS
    assert not (archive.FOLDER_CONTENT_WRITERS & archive.NOT_FOLDER_CONTENT_WRITERS)
    unclassified, stale = public - classified, classified - public
    assert public == classified, f"unclassified: {unclassified}; stale: {stale}"


@pytest.mark.parametrize("name", sorted(WRITER_CASES))
def test_each_folder_content_writer_marks_its_session_folder(name: str, tmp_path: Path) -> None:
    root = proven_root(tmp_path)
    folder = session_dir(root)
    assert marker_files(root) == []
    WRITER_CASES[name](folder, root)
    marked = {json.loads(p.read_text(encoding="utf-8"))["folder"] for p in marker_files(root)}
    assert folder.relative_to(root).as_posix() in marked, f"{name} wrote but did not mark"


def test_a_writer_that_writes_nothing_does_not_mark(tmp_path: Path) -> None:
    root = proven_root(tmp_path)
    folder = session_dir(root)
    archive.write_prompts(folder, b"x\n")
    for path in marker_files(root):
        store.atomic_write(path, b"")  # spoil it, so only a NEW mark would show
    archive.write_prompts(folder, b"x\n")
    assert all(p.read_bytes() == b"" for p in marker_files(root))


# ---------------------------------------------------------------------------
# Condition 2: fail toward the full check
# ---------------------------------------------------------------------------


def test_no_recorded_check_means_the_full_check(tmp_path: Path) -> None:
    root = proven_root(tmp_path)
    warehouse = tmp_path / "warehouse"
    warehouse.mkdir()
    assert archive.dirty_folders(warehouse, root) is None


def test_after_a_recorded_check_only_marked_folders_are_dirty(tmp_path: Path) -> None:
    root = proven_root(tmp_path)
    warehouse = tmp_path / "warehouse"
    warehouse.mkdir()
    archive.mark_checked(warehouse, datetime.now(UTC))
    assert archive.dirty_folders(warehouse, root) == frozenset()
    folder = session_dir(root)
    archive.mark_dirty(folder)
    assert archive.dirty_folders(warehouse, root) == {folder.relative_to(root).as_posix()}


def test_a_mark_well_before_the_last_check_no_longer_counts(tmp_path: Path) -> None:
    root = proven_root(tmp_path)
    warehouse = tmp_path / "warehouse"
    warehouse.mkdir()
    archive.mark_dirty(session_dir(root))
    archive.mark_checked(warehouse, datetime.now(UTC) + archive.DIRTY_MARGIN * 3)
    assert archive.dirty_folders(warehouse, root) == frozenset()


def test_a_malformed_marker_means_the_full_check(tmp_path: Path) -> None:
    root = proven_root(tmp_path)
    warehouse = tmp_path / "warehouse"
    warehouse.mkdir()
    archive.mark_checked(warehouse, datetime.now(UTC))
    archive.mark_dirty(session_dir(root))
    store.atomic_write(marker_files(root)[0], b"{not json")
    assert archive.dirty_folders(warehouse, root) is None


def test_a_malformed_check_record_means_the_full_check(tmp_path: Path) -> None:
    root = proven_root(tmp_path)
    warehouse = tmp_path / "warehouse"
    warehouse.mkdir()
    store.atomic_write(warehouse / archive.CHECKED_FILE, b"garbage")
    assert archive.dirty_folders(warehouse, root) is None


def test_a_failed_mark_is_logged_and_forces_the_full_check(
    ccw_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "archive"
    configure(ccw_env, target)
    plant_parent(ccw_env)
    assert run_cli(["sweep"]).code == 0
    warehouse = warehouse_root(ccw_env)
    assert archive.dirty_folders(warehouse, target) is not None  # control: selective now

    real = store.atomic_write

    def refuse_markers(path: Path, data: bytes, *, check: bool = False) -> None:
        if archive.DIRTY_DIR in path.parts:
            raise OSError(5, "Input/output error", str(path))
        real(path, data, check=check)

    monkeypatch.setattr(store, "atomic_write", refuse_markers)
    plant_parent(ccw_env, agent=AGENT_2)  # a new sub-agent: the writer must mark
    result = run_cli(["sweep"])
    monkeypatch.setattr(store, "atomic_write", real)
    assert result.code == 0, result.err

    log = (warehouse / "logs" / "capture.jsonl").read_text(encoding="utf-8")
    failed = [json.loads(line) for line in log.splitlines() if archive.MARK_FAILED in line]
    assert failed, "a mark that failed left no line in capture.jsonl (F7)"
    assert archive.dirty_folders(warehouse, target) is None


# ---------------------------------------------------------------------------
# Condition 3: the cheap check still compares the transcript's source hash
# ---------------------------------------------------------------------------


def test_the_shallow_check_still_refuses_a_different_source_hash(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    target = tmp_path / "archive"
    configure(ccw_env, target)
    plant_parent(ccw_env)
    assert run_cli(["sweep"]).code == 0
    folder = parent_folder(target)
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    good = str(manifest["source_hash"])
    assert archive.folder_is_current(folder, good, OPTS, deep=False)
    assert not archive.folder_is_current(folder, "0" * 64, OPTS, deep=False)


def test_the_shallow_check_refuses_a_manifest_without_the_listing_keys(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    target = tmp_path / "archive"
    configure(ccw_env, target)
    plant_parent(ccw_env)
    assert run_cli(["sweep"]).code == 0
    folder = parent_folder(target)
    path = folder / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    good = str(manifest["source_hash"])
    del manifest["subagents"]
    store.atomic_write(path, json.dumps(manifest).encode())
    assert not archive.folder_is_current(folder, good, OPTS, deep=False)


def test_the_shallow_check_does_not_open_subagent_or_companion_files(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    target = tmp_path / "archive"
    configure(ccw_env, target)
    plant_parent(ccw_env)
    assert run_cli(["sweep"]).code == 0
    folder = parent_folder(target)
    good = str(json.loads((folder / "manifest.json").read_text())["source_hash"])
    with record_opens(folder / archive.SUBAGENTS_DIR) as deep_opens:
        assert archive.folder_is_current(folder, good, OPTS)
    assert deep_opens, "control failed: the full check never opened a sub-agent file"
    with record_opens(folder / archive.SUBAGENTS_DIR) as shallow_opens:
        assert archive.folder_is_current(folder, good, OPTS, deep=False)
    assert shallow_opens == []


# ---------------------------------------------------------------------------
# End to end: the sweep-triggered build
# ---------------------------------------------------------------------------


def test_the_first_sweep_after_the_upgrade_runs_the_full_check(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    """No recorded check yet, so every head gets the deep check: the instrument's
    control for the test below, and condition 2's 'first run after reinstall'."""
    target = tmp_path / "archive"
    configure(ccw_env, target)
    plant_parent(ccw_env)
    assert run_cli(["sweep"]).code == 0
    warehouse = warehouse_root(ccw_env)
    # As if never recorded: moved aside, inside this test's own tmp_path.
    os.replace(warehouse / archive.CHECKED_FILE, tmp_path / "checked-aside.json")
    plant_other(ccw_env)
    with record_opens(parent_folder(target)) as opens:
        assert run_cli(["sweep"]).code == 0
    assert any(p.endswith(f"{AGENT}.jsonl") for p in opens), opens
    assert (warehouse / archive.CHECKED_FILE).is_file()


def test_a_sweep_that_stores_one_session_does_not_rehash_an_unmarked_folder(
    ccw_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """THE FIX, black-box. A second session arrives, the build runs, and the
    first session's archived sub-agent is never opened, because nothing marked
    its folder since the last recorded check."""
    target = tmp_path / "archive"
    configure(ccw_env, target)
    plant_parent(ccw_env)
    assert run_cli(["sweep"]).code == 0
    warehouse = warehouse_root(ccw_env)
    # Age every marker the first sweep made past the margin, as a real night does.
    archive.mark_checked(warehouse, datetime.now(UTC) + archive.DIRTY_MARGIN * 3)
    plant_other(ccw_env)
    archived = archived_subagent_jsonl(target)
    assert archived
    # Only the BUILD's opens: the sweep's own sub-agent pass still compares
    # each sub-agent with its archived copy (ticket 37's follow-up, out of
    # this fix's scope and on the backlog).
    real = build.build
    opens: list[str] = []
    ran: list[bool] = []

    def recorded_build(*args: object, **kwargs: object) -> object:
        with record_opens(parent_folder(target)) as inside:
            report = real(*args, **kwargs)  # type: ignore[arg-type]
        opens.extend(inside)
        ran.append(True)
        return report

    monkeypatch.setattr(build, "build", recorded_build)
    result = run_cli(["sweep"])
    assert result.code == 0, result.err
    assert ran, "control failed: the sweep did not build"
    assert opens, "control failed: the build opened nothing in the folder"
    assert not [p for p in opens if p in archived], opens
    other = [p for p in target.glob(f"*/*_{OTHER}") if p.is_dir()]
    assert other and (other[0] / "manifest.json").is_file()


def test_a_new_subagent_in_an_old_folder_still_reaches_its_manifest(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    """The case the deep check exists for: the sweep files a new sub-agent into a
    folder rendered long ago. Its writer marks the folder, so the build re-checks
    it and the manifest lists both sub-agents."""
    target = tmp_path / "archive"
    configure(ccw_env, target)
    plant_parent(ccw_env)
    assert run_cli(["sweep"]).code == 0
    warehouse = warehouse_root(ccw_env)
    archive.mark_checked(warehouse, datetime.now(UTC) - archive.DIRTY_MARGIN * 3)
    plant_other(ccw_env)  # so the sweep stores something and builds
    plant_parent(ccw_env, agent=AGENT_2)
    assert run_cli(["sweep"]).code == 0
    manifest = json.loads((parent_folder(target) / "manifest.json").read_text())
    listed = json.dumps(manifest["subagents"])
    assert AGENT in listed and AGENT_2 in listed


def test_a_hook_mark_made_during_a_build_survives_that_build(
    ccw_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Condition 4b. A mark made while the build runs is newer than the build's
    start, which is the time the build records, so the next build still sees it."""
    target = tmp_path / "archive"
    configure(ccw_env, target)
    plant_parent(ccw_env)
    assert run_cli(["sweep"]).code == 0
    warehouse = warehouse_root(ccw_env)
    archive.mark_checked(warehouse, datetime.now(UTC) + archive.DIRTY_MARGIN * 3)
    folder = parent_folder(target)
    relative = folder.relative_to(target).as_posix()

    real = build.build
    marked: list[datetime] = []

    def build_with_a_hook_mark(*args: object, **kwargs: object) -> object:
        report = real(*args, **kwargs)  # type: ignore[arg-type]
        # The hook's mark, made after the build checked this folder and before
        # the sweep records the check: a mark the running build never saw.
        archive.mark_dirty(folder)
        marked.append(datetime.now(UTC))
        return report

    monkeypatch.setattr(build, "build", build_with_a_hook_mark)
    plant_other(ccw_env)
    assert run_cli(["sweep"]).code == 0
    assert marked, "control failed: the build never ran"
    dirty = archive.dirty_folders(warehouse, target)
    assert dirty is not None and relative in dirty


def test_a_hand_run_build_keeps_the_full_check(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    """`ccw build` by hand is the operator's full check, and stays one."""
    target = tmp_path / "archive"
    configure(ccw_env, target)
    plant_parent(ccw_env)
    assert run_cli(["sweep"]).code == 0
    archive.mark_checked(warehouse_root(ccw_env), datetime.now(UTC) + timedelta(days=9))
    with record_opens(parent_folder(target)) as opens:
        assert run_cli(["build"]).code == 0
    assert any(p.endswith(f"{AGENT}.jsonl") for p in opens), opens


# ---------------------------------------------------------------------------
# The dry run's wording (the 6,828 that read as sessions to store)
# ---------------------------------------------------------------------------


def test_the_dry_run_counts_subagents_apart_from_sessions_to_store(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    target = tmp_path / "archive"
    configure(ccw_env, target)
    plant_parent(ccw_env)
    result = run_cli(["sweep", "--dry-run"])
    assert result.code == 0, result.err
    summary = result.out.strip().splitlines()[-1]
    assert "1 would be stored" in summary, summary
    assert "1 sub-agent(s) to check" in summary, summary
