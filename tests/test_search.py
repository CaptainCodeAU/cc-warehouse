"""Oracle tests for `ccw search` across several archive roots (#8549).

Contract: BRAINSTORM v1.1 ("FTS5 search projection", "`ccw search` CLI:
session-level AND message-level hits, snippets, `s:` keys, project/date
filters"), widened to several machines' archive roots; DESIGN 15 entry
2026-12-10. The index lives in the warehouse folder and is disposable; every
archive root is only ever READ.

Written before the implementation (HARNESS 5).
"""

import json
import os
import sqlite3
from pathlib import Path

import pytest

from conftest import (
    basic_session,
    entry,
    jsonl,
    lock_held_elsewhere,
    mark_archive,
    record_opens,
    run_cli,
    warehouse_root,
    write_transcript,
)

UUID_A = "aaaaaaaa-1111-2222-3333-444444444444"
UUID_B = "bbbbbbbb-1111-2222-3333-444444444444"
UUID_C = "cccccccc-1111-2222-3333-444444444444"


def _folder(
    root: Path, label: str, uuid: str, data: bytes, stamp: str = "20260105-100000+0000"
) -> Path:
    folder = root / label / f"{stamp}_{uuid}"
    folder.mkdir(parents=True)
    (folder / f"{uuid}.jsonl").write_bytes(data)
    return folder


def _session(uuid: str, prompt: str, answer: str, day: str = "2026-01-05") -> bytes:
    return jsonl(
        entry("user", prompt, f"{day}T10:00:00.000Z", session_id=uuid),
        entry(
            "assistant",
            [{"type": "text", "text": answer}],
            f"{day}T10:00:05.000Z",
            session_id=uuid,
        ),
        entry(
            "assistant",
            [{"type": "text", "text": "A second reply about nothing."}],
            f"{day}T10:00:09.000Z",
            session_id=uuid,
        ),
    )


def _write_config(env: dict[str, str], roots: dict[str, dict[str, str]], extra: str = "") -> None:
    config = Path(env["HOME"]) / ".config" / "cc-warehouse" / "config.toml"
    config.parent.mkdir(parents=True, exist_ok=True)
    lines = [extra] if extra else []
    for machine, table in roots.items():
        lines.append(f"[search.roots.{machine}]")
        lines.extend(f"{key} = {json.dumps(value)}" for key, value in table.items())
    config.write_text("\n".join(lines) + "\n")


def _snapshot(root: Path) -> dict[str, tuple[bytes, int]]:
    snap: dict[str, tuple[bytes, int]] = {}
    for path in sorted(root.rglob("*")):
        rel = str(path.relative_to(root))
        stat = path.stat()
        snap[rel] = (path.read_bytes() if path.is_file() else b"", stat.st_mtime_ns)
    return snap


@pytest.fixture()
def two_roots(ccw_env: dict[str, str], tmp_path: Path) -> tuple[Path, Path]:
    """Two machines' archive roots: `alpha` holds 2 sessions, `beta` 1."""
    alpha = mark_archive(tmp_path / "alpha-root")
    beta = mark_archive(tmp_path / "beta-root")
    _folder(
        alpha,
        "widget",
        UUID_A,
        _session(UUID_A, "Where is the zebracorn config?", "In the stable."),
    )
    _folder(
        alpha, "gadget", UUID_B, _session(UUID_B, "Tune the flux capacitor", "Tuned the capacitor.")
    )
    _folder(
        beta,
        "widget",
        UUID_C,
        _session(UUID_C, "Feed the zebracorn please", "Fed it hay.", day="2026-03-01"),
        stamp="20260301-090000+0000",
    )
    _write_config(ccw_env, {"alpha": {"path": str(alpha)}, "beta": {"path": str(beta)}})
    return alpha, beta


def test_update_then_search_names_machine_label_date_key_and_snippet(
    two_roots: tuple[Path, Path],
) -> None:
    update = run_cli(["search", "--update"])
    assert update.code == 0, update.err
    result = run_cli(["search", "zebracorn"])
    assert result.code == 0, result.err
    lines = result.out
    assert "alpha" in lines and "beta" in lines
    assert "widget" in lines
    assert "2026-01-05" in lines and "2026-03-01" in lines
    import hashlib

    key_a = hashlib.sha256(
        (
            two_roots[0] / "widget" / f"20260105-100000+0000_{UUID_A}" / f"{UUID_A}.jsonl"
        ).read_bytes()
    ).hexdigest()[:12]
    assert f"s:{key_a}" in lines
    # a snippet with the match marked
    assert "[zebracorn]" in lines.lower()
    # the gadget session does not mention it
    assert "gadget" not in lines


def test_every_word_is_required_and_punctuation_never_errors(two_roots: tuple[Path, Path]) -> None:
    assert run_cli(["search", "--update"]).code == 0
    both = run_cli(["search", "zebracorn", "hay"])
    assert both.code == 0
    assert "beta" in both.out and "alpha" not in both.out
    odd = run_cli(["search", "C++", "foo-bar", '"', "AND", "NEAR("])
    assert odd.code == 0, odd.err


def test_message_level_hits_name_role_and_time(two_roots: tuple[Path, Path]) -> None:
    assert run_cli(["search", "--update"]).code == 0
    result = run_cli(["search", "--messages", "capacitor"])
    assert result.code == 0, result.err
    hit_lines = [line for line in result.out.splitlines() if "gadget" in line]
    # two messages mention it: the prompt and the reply
    assert len(hit_lines) == 2, result.out
    assert any("user" in line for line in hit_lines)
    assert any("assistant" in line for line in hit_lines)


def test_filters_machine_and_project(two_roots: tuple[Path, Path]) -> None:
    assert run_cli(["search", "--update"]).code == 0
    only_beta = run_cli(["search", "--machine", "beta", "zebracorn"])
    assert "beta" in only_beta.out and "alpha" not in only_beta.out
    only_gadget = run_cli(["search", "--project", "gadget", "the"])
    assert "gadget" in only_gadget.out and "widget" not in only_gadget.out
    windowed = run_cli(["search", "--since", "2026-02-01", "zebracorn"])
    assert "beta" in windowed.out and "alpha" not in windowed.out


def test_fts_syntax_error_is_a_plain_message_exit_2(two_roots: tuple[Path, Path]) -> None:
    assert run_cli(["search", "--update"]).code == 0
    result = run_cli(["search", "--fts", "zebracorn AND ("])
    assert result.code == 2
    assert result.err.startswith("Error:")
    assert "Traceback" not in result.err


def test_search_before_any_update_says_so(two_roots: tuple[Path, Path]) -> None:
    result = run_cli(["search", "zebracorn"])
    assert result.code == 2
    assert "--update" in result.err


def test_nothing_is_written_under_any_root(two_roots: tuple[Path, Path]) -> None:
    alpha, beta = two_roots
    before = (_snapshot(alpha), _snapshot(beta))
    assert run_cli(["search", "--update"]).code == 0
    assert run_cli(["search", "zebracorn"]).code == 0
    assert run_cli(["search", "--messages", "zebracorn"]).code == 0
    assert run_cli(["search", "--update", "--rebuild"]).code == 0
    assert (_snapshot(alpha), _snapshot(beta)) == before


def test_index_lives_in_the_warehouse_folder(
    ccw_env: dict[str, str], two_roots: tuple[Path, Path]
) -> None:
    assert run_cli(["search", "--update"]).code == 0
    assert (warehouse_root(ccw_env) / "search.sqlite").is_file()


def test_unchanged_folder_is_not_reread(two_roots: tuple[Path, Path]) -> None:
    alpha, _beta = two_roots
    assert run_cli(["search", "--update"]).code == 0
    with record_opens(alpha) as opened:
        again = run_cli(["search", "--update"])
    assert again.code == 0
    assert not [p for p in opened if p.endswith(".jsonl")], opened


def test_a_grown_session_is_reread(two_roots: tuple[Path, Path]) -> None:
    alpha, _beta = two_roots
    assert run_cli(["search", "--update"]).code == 0
    jsonl_path = alpha / "widget" / f"20260105-100000+0000_{UUID_A}" / f"{UUID_A}.jsonl"
    with jsonl_path.open("ab") as handle:
        handle.write(
            jsonl(
                entry(
                    "user",
                    "Also polish the quokkatron",
                    "2026-01-05T11:00:00.000Z",
                    session_id=UUID_A,
                )
            )
        )
    assert run_cli(["search", "--update"]).code == 0
    result = run_cli(["search", "quokkatron"])
    assert "alpha" in result.out


def test_a_folder_gone_from_its_root_leaves_the_index(two_roots: tuple[Path, Path]) -> None:
    import shutil

    alpha, _beta = two_roots
    assert run_cli(["search", "--update"]).code == 0
    shutil.move(str(alpha / "gadget"), str(alpha.parent / "moved-away"))
    assert run_cli(["search", "--update"]).code == 0
    assert "gadget" not in run_cli(["search", "capacitor"]).out


def test_unreachable_root_is_reported_never_silently_skipped(two_roots: tuple[Path, Path]) -> None:
    _alpha, beta = two_roots
    assert run_cli(["search", "--update"]).code == 0
    marker = beta / "_archive-root.json"
    held = marker.read_bytes()
    marker.unlink()
    try:
        update = run_cli(["search", "--update"])
        assert update.code == 1
        assert "beta" in update.out + update.err
        assert "not reachable" in (update.out + update.err)
        # its rows are kept, and every search says they may be stale
        result = run_cli(["search", "zebracorn"])
        assert result.code == 0
        assert "beta" in result.out
        assert "not reachable" in result.out + result.err
    finally:
        marker.write_bytes(held)


def test_a_root_that_never_existed_is_reported(ccw_env: dict[str, str], tmp_path: Path) -> None:
    alpha = mark_archive(tmp_path / "alpha-root")
    _folder(alpha, "widget", UUID_A, _session(UUID_A, "zebracorn", "ok"))
    _write_config(
        ccw_env, {"alpha": {"path": str(alpha)}, "ghost": {"path": str(tmp_path / "nope")}}
    )
    update = run_cli(["search", "--update"])
    assert update.code == 1
    assert "ghost" in update.out + update.err
    assert "alpha" in run_cli(["search", "zebracorn"]).out


def test_a_broken_transcript_does_not_stop_the_rest(two_roots: tuple[Path, Path]) -> None:
    alpha, _beta = two_roots
    bad = alpha / "widget" / f"20260106-100000+0000_{'d' * 8}-1111-2222-3333-444444444444"
    bad.mkdir()
    bad_file = bad / f"{'d' * 8}-1111-2222-3333-444444444444.jsonl"
    bad_file.write_bytes(b'\xff\xfe not json at all\n{"type": "user", "message": 7}\n')
    unreadable = alpha / "widget" / f"20260107-100000+0000_{'e' * 8}-1111-2222-3333-444444444444"
    unreadable.mkdir()
    locked = unreadable / f"{'e' * 8}-1111-2222-3333-444444444444.jsonl"
    locked.write_bytes(basic_session(session_id=f"{'e' * 8}-1111-2222-3333-444444444444"))
    locked.chmod(0)
    try:
        if os.access(locked, os.R_OK):
            pytest.skip("running as a user who can read a mode-000 file")
        update = run_cli(["search", "--update"])
        assert update.code == 1
        assert "FAILED" in update.err
        assert "alpha" in run_cli(["search", "zebracorn"]).out
        assert "beta" in run_cli(["search", "zebracorn"]).out
    finally:
        locked.chmod(0o600)


def test_hidden_sessions_are_marked_and_left_out_unless_all(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    alpha = mark_archive(tmp_path / "alpha-root")
    # machine text only (no summary candidate) and no reply: the parser hides it
    _folder(
        alpha,
        "widget",
        UUID_A,
        jsonl(
            entry(
                "user",
                "<command-name>/zebracorn</command-name>",
                "2026-01-05T10:00:00.000Z",
                session_id=UUID_A,
            )
        ),
    )
    _folder(
        alpha,
        "widget",
        UUID_B,
        _session(UUID_B, "Real zebracorn work", "Done."),
        stamp="20260106-100000+0000",
    )
    _write_config(ccw_env, {"alpha": {"path": str(alpha)}})
    assert run_cli(["search", "--update"]).code == 0
    default = run_cli(["search", "zebracorn"])
    assert "2026-01-06" in default.out
    assert "2026-01-05" not in default.out
    everything = run_cli(["search", "--all", "zebracorn"])
    assert "2026-01-05" in everything.out
    hidden_lines = [line for line in everything.out.splitlines() if "2026-01-05" in line]
    assert hidden_lines and "hidden" in hidden_lines[0]


def test_local_root_prints_the_catalogs_key(ccw_env: dict[str, str], tmp_path: Path) -> None:
    """Starter's tweak (a): a hit on this machine's own archive root carries the
    catalog's s: key, so `ccw render --session s:<key>` works on it."""
    archive_root = mark_archive(tmp_path / "local-archive")
    config = Path(ccw_env["HOME"]) / ".config" / "cc-warehouse" / "config.toml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        f'archive_root = "{archive_root}"\n[search.roots.here]\npath = "{archive_root}"\n'
    )
    write_transcript(ccw_env, _session(UUID_A, "zebracorn", "ok"), session_id=UUID_A)
    assert run_cli(["sweep"]).code == 0
    conn = sqlite3.connect(warehouse_root(ccw_env) / "catalog.sqlite")
    (short,) = conn.execute(
        "SELECT short FROM session WHERE session_uuid = ?", (UUID_A,)
    ).fetchone()
    conn.close()
    assert run_cli(["search", "--update"]).code == 0
    result = run_cli(["search", "zebracorn"])
    assert f"s:{short}" in result.out
    assert "here" in result.out


def test_default_root_is_archive_root_named_by_host(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    import socket

    archive_root = mark_archive(tmp_path / "local-archive")
    _folder(archive_root, "widget", UUID_A, _session(UUID_A, "zebracorn", "ok"))
    config = Path(ccw_env["HOME"]) / ".config" / "cc-warehouse" / "config.toml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(f'archive_root = "{archive_root}"\n')
    assert run_cli(["search", "--update"]).code == 0
    host = socket.gethostname().split(".")[0]
    assert host in run_cli(["search", "zebracorn"]).out


def test_no_roots_at_all_is_a_usage_error(ccw_env: dict[str, str]) -> None:
    result = run_cli(["search", "--update"])
    assert result.code == 2
    assert result.err.startswith("Error:")


def test_local_root_is_skipped_while_the_sweep_runs(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    """Starter's tweak (c): never a second heavy reader over the local root
    while `ccw sweep` holds its lock. Said, skipped, exit 1, rows kept."""
    archive_root = mark_archive(tmp_path / "local-archive")
    _folder(archive_root, "widget", UUID_A, _session(UUID_A, "zebracorn", "ok"))
    config = Path(ccw_env["HOME"]) / ".config" / "cc-warehouse" / "config.toml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        f'archive_root = "{archive_root}"\n[search.roots.here]\npath = "{archive_root}"\n'
    )
    assert run_cli(["search", "--update"]).code == 0
    root = warehouse_root(ccw_env)
    with lock_held_elsewhere(root, "sweep"), record_opens(archive_root) as opened:
        update = run_cli(["search", "--update"])
    assert update.code == 1
    assert "sweep" in update.out + update.err
    assert not opened
    assert "here" in run_cli(["search", "zebracorn"]).out


def test_mount_url_is_used_and_only_what_was_mounted_is_unmounted(
    ccw_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cc_warehouse import search

    away = tmp_path / "away-root"
    staged = tmp_path / "staged"
    mark_archive(staged)
    _folder(staged, "widget", UUID_A, _session(UUID_A, "zebracorn", "ok"))
    present = mark_archive(tmp_path / "present-root")
    _folder(present, "gadget", UUID_B, _session(UUID_B, "zebracorn too", "ok"))
    calls: list[tuple[str, str]] = []

    def fake_mount(url: str, path: Path) -> list[Path]:
        calls.append(("mount", url))
        staged.rename(path)
        return [path]

    def fake_unmount(path: Path) -> str | None:
        calls.append(("unmount", str(path)))
        path.rename(staged)
        return None

    monkeypatch.setattr(search, "mount_share", fake_mount)
    monkeypatch.setattr(search, "unmount_share", fake_unmount)
    _write_config(
        ccw_env,
        {
            "away": {"path": str(away), "mount": "smb://someone@example.invalid/away"},
            "present": {"path": str(present), "mount": "smb://someone@example.invalid/present"},
        },
    )
    update = run_cli(["search", "--update"])
    assert update.code == 0, update.out + update.err
    assert calls == [("mount", "smb://someone@example.invalid/away"), ("unmount", str(away))]
    result = run_cli(["search", "zebracorn"])
    assert "away" in result.out and "present" in result.out


def test_search_is_in_the_help(ccw_env: dict[str, str]) -> None:
    assert "search" in run_cli(["-h"]).out
    assert "--update" in run_cli(["search", "-h"]).out


def test_a_word_with_no_letters_does_not_empty_the_search(two_roots: tuple[Path, Path]) -> None:
    """Review finding 1: `?` as its own word matched nothing, so every session
    dropped out of a session search."""
    assert run_cli(["search", "--update"]).code == 0
    result = run_cli(["search", "zebracorn", "?", "&", "\u2014"])
    assert result.code == 0, result.err
    assert "alpha" in result.out and "beta" in result.out
    only_punctuation = run_cli(["search", "?"])
    assert only_punctuation.code == 2
    assert only_punctuation.err.startswith("Error:")


def test_a_root_taken_out_of_the_config_leaves_the_index(
    ccw_env: dict[str, str], two_roots: tuple[Path, Path]
) -> None:
    """Review finding 2: a renamed root was listed twice, forever, with no note."""
    alpha, beta = two_roots
    assert run_cli(["search", "--update"]).code == 0
    _write_config(ccw_env, {"gamma": {"path": str(alpha)}, "beta": {"path": str(beta)}})
    update = run_cli(["search", "--update", "--rebuild"])
    assert update.code == 0, update.err
    assert "alpha" in update.out and "no longer" in update.out
    result = run_cli(["search", "zebracorn"])
    assert "gamma" in result.out
    assert "alpha" not in result.out


def test_a_share_mounted_under_another_name_is_still_unmounted(
    ccw_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review finding 3: a share macOS mounts as `<name>-1` is reported and
    unmounted, never left behind."""
    from cc_warehouse import search

    away = tmp_path / "away-root"
    elsewhere = tmp_path / "away-root-1"
    unmounted: list[Path] = []

    def fake_mount(url: str, path: Path) -> list[Path]:
        del url, path
        elsewhere.mkdir()
        return [elsewhere]

    def fake_unmount(path: Path) -> str | None:
        unmounted.append(path)
        return None

    monkeypatch.setattr(search, "mount_share", fake_mount)
    monkeypatch.setattr(search, "unmount_share", fake_unmount)
    _write_config(
        ccw_env, {"away": {"path": str(away), "mount": "smb://someone@example.invalid/away"}}
    )
    update = run_cli(["search", "--update"])
    assert update.code == 1
    assert "not reachable" in update.out
    assert unmounted == [elsewhere]


def test_unmount_retries_and_judges_by_the_mount_point(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live finding, 10 Dec 2026: after a long read, `diskutil unmount` failed
    for 2 of 3 shares and one that reported success stayed mounted. The unmount
    tries again, and only a mount point that is gone counts as unmounted."""
    import subprocess

    from cc_warehouse import search

    monkeypatch.setattr(search, "UNMOUNT_WAIT_SECONDS", 0.0)
    point = tmp_path / "share"
    point.mkdir()
    state = {"calls": 0, "mounted": 1, "succeed_on": 3}

    def fake_run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        state["calls"] += 1
        if state["calls"] < state["succeed_on"]:
            return subprocess.CompletedProcess(args, 1, "", "Resource busy")
        if state["succeed_on"] > 0:
            state["mounted"] = 0
        return subprocess.CompletedProcess(args, 0, "Unmount successful", "")

    def fake_ismount(_path: object) -> bool:
        return bool(state["mounted"])

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(os.path, "ismount", fake_ismount)
    assert search.unmount_share(point) is None
    assert state["calls"] == 3

    # exit 0 every time, but the mount point never goes: a failure, with words
    state.update(calls=0, mounted=1, succeed_on=0)
    problem = search.unmount_share(point)
    assert problem is not None and "still mounted" in problem
    assert state["calls"] == search.UNMOUNT_TRIES


def test_a_failed_unmount_is_reported_with_its_reason(
    ccw_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cc_warehouse import search

    away = tmp_path / "away-root"
    staged = mark_archive(tmp_path / "staged")
    _folder(staged, "widget", UUID_A, _session(UUID_A, "zebracorn", "ok"))

    def fake_mount(url: str, path: Path) -> list[Path]:
        del url
        staged.rename(path)
        return [path]

    monkeypatch.setattr(search, "mount_share", fake_mount)

    def busy(_path: Path) -> str | None:
        return "Resource busy"

    monkeypatch.setattr(search, "unmount_share", busy)
    _write_config(
        ccw_env, {"away": {"path": str(away), "mount": "smb://someone@example.invalid/away"}}
    )
    update = run_cli(["search", "--update"])
    assert update.code == 1
    assert "could not unmount" in update.err and "Resource busy" in update.err


def test_a_quoted_argument_is_a_phrase(two_roots: tuple[Path, Path]) -> None:
    """Live finding, 10 Dec 2026: a quoted phrase split into loose words let
    long sessions full of common words outrank the one holding the phrase."""
    assert run_cli(["search", "--update"]).code == 0
    in_order = run_cli(["search", "zebracorn config"])
    assert "alpha" in in_order.out, in_order.out
    assert "beta" not in in_order.out
    out_of_order = run_cli(["search", "config zebracorn"])
    assert "alpha" not in out_of_order.out
    loose = run_cli(["search", "config", "zebracorn"])
    assert "alpha" in loose.out


def test_a_skipped_root_is_named_plainly_in_the_footer(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    """cc-warehouse-main, 10 Dec 2026: the footer read "fonzmini was sweep
    running at the last update; its hits date from never"."""
    archive_root = mark_archive(tmp_path / "local-archive")
    _folder(archive_root, "widget", UUID_A, _session(UUID_A, "zebracorn here", "ok"))
    away = mark_archive(tmp_path / "away-archive")
    _folder(away, "gadget", UUID_B, _session(UUID_B, "zebracorn away", "ok"))
    config = Path(ccw_env["HOME"]) / ".config" / "cc-warehouse" / "config.toml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        f'archive_root = "{archive_root}"\n'
        f'[search.roots.here]\npath = "{archive_root}"\n'
        f'[search.roots.away]\npath = "{away}"\n'
    )
    root = warehouse_root(ccw_env)
    with lock_held_elsewhere(root, "sweep"):
        assert run_cli(["search", "--update"]).code == 1
    first = run_cli(["search", "zebracorn"])
    assert "search: note: here: not indexed yet (skipped while its sweep or build ran)" in first.out
    assert "never" not in first.out

    assert run_cli(["search", "--update"]).code == 0
    assert "note:" not in run_cli(["search", "zebracorn"]).out
    with lock_held_elsewhere(root, "sweep"):
        assert run_cli(["search", "--update"]).code == 1
    later = run_cli(["search", "zebracorn"])
    assert "search: note: here: hits date from " in later.out
    assert "; at the last update, skipped while its sweep or build ran" in later.out


def test_the_local_root_waits_for_every_batch_lock_doctor_knows(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    """Live finding, 10 Dec 2026: the sweep job's archive build runs under
    "build" after "sweep" is released, and the update read the archive then."""
    from cc_warehouse import doctor, search

    assert set(search.BATCH_LOCKS) == set(doctor._BATCH_LOCK_NAMES)  # pyright: ignore[reportPrivateUsage]
    archive_root = mark_archive(tmp_path / "local-archive")
    _folder(archive_root, "widget", UUID_A, _session(UUID_A, "zebracorn", "ok"))
    config = Path(ccw_env["HOME"]) / ".config" / "cc-warehouse" / "config.toml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        f'archive_root = "{archive_root}"\n[search.roots.here]\npath = "{archive_root}"\n'
    )
    root = warehouse_root(ccw_env)
    with lock_held_elsewhere(root, "build"), record_opens(archive_root) as opened:
        update = run_cli(["search", "--update"])
    assert update.code == 1
    assert "SKIPPED" in update.out
    assert not opened


def test_system_tools_are_called_by_absolute_path() -> None:
    """Live finding, 10 Dec 2026: with /usr/sbin off PATH every unmount failed."""
    from cc_warehouse import search

    assert search.DISKUTIL.startswith("/") and search.OSASCRIPT.startswith("/")


def test_a_failed_unmount_is_not_called_unmounted(
    ccw_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cc_warehouse import search

    away = tmp_path / "away-root"
    staged = mark_archive(tmp_path / "staged")
    _folder(staged, "widget", UUID_A, _session(UUID_A, "zebracorn", "ok"))

    def fake_mount(url: str, path: Path) -> list[Path]:
        del url
        staged.rename(path)
        return [path]

    def busy(_path: Path) -> str | None:
        return "Resource busy"

    monkeypatch.setattr(search, "mount_share", fake_mount)
    monkeypatch.setattr(search, "unmount_share", busy)
    _write_config(
        ccw_env, {"away": {"path": str(away), "mount": "smb://someone@example.invalid/away"}}
    )
    update = run_cli(["search", "--update"])
    assert "then unmounted" not in update.out
    assert "NOT unmounted" in update.out


def test_project_matches_the_same_project_under_each_machines_label(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    """Gavin, 10 Dec 2026 (via cc-warehouse-main): one project is worked on
    several machines, and each machine's label carries its own path prefix.
    `--project NAME` matches a label equal to NAME or ending in `-NAME`, and
    the footer names the labels when it matched more than one."""
    one = mark_archive(tmp_path / "one")
    two = mark_archive(tmp_path / "two")
    _folder(one, "Scaffoldings-dots", UUID_A, _session(UUID_A, "zebracorn here", "ok"))
    _folder(two, "winadmin-dots", UUID_B, _session(UUID_B, "zebracorn there", "ok"))
    _folder(two, "otherdots", UUID_C, _session(UUID_C, "zebracorn not this", "ok"))
    _write_config(ccw_env, {"one": {"path": str(one)}, "two": {"path": str(two)}})
    assert run_cli(["search", "--update"]).code == 0

    both = run_cli(["search", "--project", "dots", "zebracorn"])
    assert both.code == 0
    assert "Scaffoldings-dots" in both.out and "winadmin-dots" in both.out
    assert "otherdots" not in both.out.replace("Scaffoldings-dots", "").replace(
        "winadmin-dots", ""
    )
    assert "--project matched 2 labels: Scaffoldings-dots, winadmin-dots" in both.out

    exact = run_cli(["search", "--project", "winadmin-dots", "zebracorn"])
    assert "winadmin-dots" in exact.out and "Scaffoldings-dots" not in exact.out
    assert "--project matched" not in exact.out

    # a name with LIKE wildcards in it is matched as text
    assert "1 of" not in run_cli(["search", "--project", "%", "zebracorn"]).out
