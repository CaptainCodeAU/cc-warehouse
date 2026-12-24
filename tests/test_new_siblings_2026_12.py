"""Oracle tests: two more files Claude Code writes beside a session (2026-12-09).

    <uuid>/subagents/model-calls/calls.jsonl.record    a request-replay record
    <uuid>/precompact.json                             a pending compaction

Both appeared with Claude Code 2.1.339 on 2026-12-08 and were found by the
ticket 38 notice: a desktop ping per session, "unarchived sibling(s) beside
<id>: model-calls. Add a copier in sidecars.py." Measured on the live machine
the day they were taken in (record #10228): 17 `calls.jsonl.record` files
(9,829 to 40,523 bytes, the only child of `model-calls/`) and 2
`precompact.json`.

THE RECORD IS APPENDED TO during a live session (3 JSONL lines per model call),
so its copier replaces a smaller archived copy only when the old bytes are a
PREFIX of the new ones (the sub-agent growth rule, `archive._appended`). Any
other difference is refused and reported, never overwritten (R5).

ITS LINES CARRY `agentId: "model-calls"`, so `archive.is_subagent` says yes to
them. The `.jsonl.record` suffix is what keeps every walker away today; these
tests pin that the copier lands them OUTSIDE the archive's `subagents/`, so a
future walker that widens its glob still finds nothing there.

THE PENDING COMPACTION EXISTS ONLY WHILE IT IS PENDING. Claude Code rewrites it
through `precompact.json.tmp` and removes it once applied, so every pass keeps
the latest AND every distinct version (`precompact-history/<sha12>.json`), and a
copy caught mid-write (not valid JSON) is skipped and picked up next time.

THE ALERT IS ONCE PER NAME, not once per session. The ping that found these
fired once for each of 17 sessions; a new unknown name now pings once.

Contract: R1, R2, R4, R5, R9, R10; FINDINGS F4, F6; section 15 rulings (c)(d)(e).
"""

import json
from pathlib import Path
from typing import cast

import pytest

from cc_warehouse import archive, notify, sidecars
from cc_warehouse.config import Config
from conftest import (
    basic_session,
    block_version,
    hook_payload,
    mark_archive,
    run_ccw,
    run_cli,
    settle_companions,
    subagent_meta,
    subagent_session,
    version_name,
    warehouse_root,
    write_transcript,
)

ZONE = "Australia/Melbourne"
PARENT = "d3111111-2222-3333-4444-555555555552"
OTHER = "d3111111-2222-3333-4444-555555555553"
AGENT = "a94d30c1d877f964d"
ENCODED = "-home-alice-projects-widget"
ENCODED_2 = "-home-alice-projects-gadget"
RECORD_NAME = "calls.jsonl.record"
MODEL_CALLS = "model-calls"
PRECOMPACT = "precompact.json"


def model_call_lines(parent: str, calls: int, source: str = "compact") -> bytes:
    """Three lines per model call, in the real shape (keys measured 2026-12-09):
    an attachment `sent`, a `type:user isMeta` prompt line, an attachment `came`.
    Every line carries agentId "model-calls" and isSidechain true."""
    out: list[bytes] = []
    for n in range(calls):
        base: dict[str, object] = {
            "agentId": MODEL_CALLS,
            "isSidechain": True,
            "sessionId": parent,
            "parentUuid": None,
            "cwd": "/home/alice/projects/widget",
            "gitBranch": "main",
            "version": "2.1.339",
            "entrypoint": "cli",
            "userType": "external",
            "timestamp": f"2026-12-08T01:0{n}:00.000Z",
        }
        out.append(json.dumps({
            **base, "type": "attachment", "uuid": f"s{n}",
            "attachment": {"type": "model_call", "phase": "sent", "source": source},
        }).encode())
        out.append(json.dumps({
            **base, "type": "user", "uuid": f"u{n}", "isMeta": True, "promptId": f"p{n}",
            "message": {"role": "user", "content": "MODELCALLPROMPT summarise the session"},
        }).encode())
        out.append(json.dumps({
            **base, "type": "attachment", "uuid": f"c{n}",
            "attachment": {"type": "model_call", "phase": "came", "source": source},
        }).encode())
    return b"\n".join(out) + b"\n"


RECORD_V1 = model_call_lines(PARENT, 1)
RECORD_V2 = model_call_lines(PARENT, 2)  # RECORD_V1 plus one more call, appended
PRE_V1 = b'{"version":7,"summaryText":"PRECOMPACTSUMMARY first"}\n'
PRE_V2 = b'{"version":7,"summaryText":"PRECOMPACTSUMMARY second, longer"}\n'


# ---------------------------------------------------------------------------
# Sandbox helpers
# ---------------------------------------------------------------------------


def configure(env: dict[str, str], archive_root: Path) -> None:
    cfg = Path(env["HOME"]) / ".config" / "cc-warehouse"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "config.toml").write_text(
        f'root = "{warehouse_root(env)}"\n'
        f'archive_timezone = "{ZONE}"\n'
        f'archive_root = "{archive_root}"\n',
        encoding="utf-8",
    )
    env["XDG_CONFIG_HOME"] = str(cfg.parent)
    mark_archive(archive_root, ZONE)


def projects(env: dict[str, str]) -> Path:
    return Path(env["HOME"]) / ".claude" / "projects"


def sidecar_root(env: dict[str, str], uuid: str = PARENT, encoded: str = ENCODED) -> Path:
    return projects(env) / encoded / uuid


def plant_session(env: dict[str, str], uuid: str = PARENT, encoded: str = ENCODED) -> Path:
    return write_transcript(
        env, basic_session(session_id=uuid), session_id=uuid, name=f"{uuid}.jsonl",
        encoded_dir=encoded,
    )


def plant_record(
    env: dict[str, str], data: bytes = RECORD_V1, uuid: str = PARENT, encoded: str = ENCODED
) -> Path:
    target = sidecar_root(env, uuid, encoded) / "subagents" / MODEL_CALLS
    target.mkdir(parents=True, exist_ok=True)
    (target / RECORD_NAME).write_bytes(data)
    return target / RECORD_NAME


def plant_precompact(
    env: dict[str, str], data: bytes = PRE_V1, uuid: str = PARENT, encoded: str = ENCODED
) -> Path:
    root = sidecar_root(env, uuid, encoded)
    root.mkdir(parents=True, exist_ok=True)
    (root / PRECOMPACT).write_bytes(data)
    return root / PRECOMPACT


def fire_hook(env: dict[str, str], transcript: Path, uuid: str = PARENT) -> None:
    result = run_ccw(["hook"], env, stdin=hook_payload(transcript, session_id=uuid))
    assert result.code == 0, result.err
    settle_companions(env)


def sweep(env: dict[str, str], *extra: str) -> str:
    result = run_ccw(["sweep", *extra], env)
    assert result.code == 0, result.err + result.out
    return result.out


def folders_of(archive_root: Path, uuid: str = PARENT) -> list[Path]:
    return sorted(archive_root.glob(f"*/*_{uuid}"))


def session_folder(archive_root: Path, uuid: str = PARENT) -> Path:
    folders = folders_of(archive_root, uuid)
    assert len(folders) == 1, f"expected one session folder, got {folders}"
    return folders[0]


def notice(folder: Path) -> dict[str, object] | None:
    path = folder / "sidecars.json"
    if not path.is_file():
        return None
    return cast(dict[str, object], json.loads(path.read_text("utf-8")))


def recorder(monkeypatch: pytest.MonkeyPatch, *, alerts_on: bool = True) -> list[str]:
    """Count alerts in-process. `notify.alert` is replaced, so turning desktop
    alerts ON here pops nothing real; it only lets the per-name record run."""
    monkeypatch.setenv("CCW_DESKTOP_ALERTS", "1" if alerts_on else "0")
    fired: list[str] = []

    def record(_config: Config, _title: str, message: str) -> None:
        fired.append(message)

    monkeypatch.setattr(notify, "alert", record)
    return fired


# ---------------------------------------------------------------------------
# (1) The scan knows both names, and only those names
# ---------------------------------------------------------------------------


def _scan_fixture(tmp_path: Path) -> tuple[Path, Path]:
    project = tmp_path / ENCODED
    project.mkdir()
    transcript = project / f"{PARENT}.jsonl"
    transcript.write_bytes(b"{}\n")
    subs = project / PARENT / "subagents"
    subs.mkdir(parents=True)
    return transcript, subs


def test_the_names_are_constants_in_the_leaf_module() -> None:
    assert sidecars.MODEL_CALLS_DIR == MODEL_CALLS
    assert sidecars.PRECOMPACT_FILE == PRECOMPACT
    assert PRECOMPACT in sidecars.SESSION_SIDECARS


def test_the_scan_no_longer_calls_either_a_stranger(tmp_path: Path) -> None:
    transcript, subs = _scan_fixture(tmp_path)
    (subs / MODEL_CALLS).mkdir()
    (subs / MODEL_CALLS / RECORD_NAME).write_bytes(RECORD_V1)
    (subs.parent / PRECOMPACT).write_bytes(PRE_V1)
    scan = sidecars.scan(transcript, PARENT)
    assert scan.unknown == ()
    assert scan.unknown_inside_subagents == ()
    assert PRECOMPACT in scan.known


def test_the_rewrite_temp_file_is_not_a_stranger(tmp_path: Path) -> None:
    """Claude Code rewrites precompact.json through precompact.json.tmp. A scan
    that lands mid-rewrite must not alert on the temp name."""
    transcript, subs = _scan_fixture(tmp_path)
    (subs.parent / f"{PRECOMPACT}.tmp").write_bytes(b"{")
    assert sidecars.scan(transcript, PARENT).unknown == ()


def test_near_miss_names_stay_unknown(tmp_path: Path) -> None:
    """The control: widening the pattern must not make it accept everything."""
    transcript, subs = _scan_fixture(tmp_path)
    (subs / "model-calls2").mkdir()
    (subs / "x.jsonl.record").write_bytes(b"{}\n")
    (subs.parent / "precompact2.json").write_bytes(b"{}\n")
    scan = sidecars.scan(transcript, PARENT)
    assert scan.unknown_inside_subagents == ("model-calls2", "x.jsonl.record")
    assert scan.unknown == ("precompact2.json",)


def test_a_new_file_inside_model_calls_is_still_reported(tmp_path: Path) -> None:
    """Only `calls.jsonl.record` was measured there. Anything else is copied (the
    copier mirrors the dir) but still named, so a new shape announces itself."""
    transcript, subs = _scan_fixture(tmp_path)
    (subs / MODEL_CALLS).mkdir()
    (subs / MODEL_CALLS / RECORD_NAME).write_bytes(RECORD_V1)
    (subs / MODEL_CALLS / "calls.jsonl").write_bytes(b"{}\n")
    assert sidecars.scan(transcript, PARENT).unknown_inside_subagents == (
        f"{MODEL_CALLS}/calls.jsonl",
    )


# ---------------------------------------------------------------------------
# (2) The fence: a level-C name that is not a sub-agent file needs a copier
# ---------------------------------------------------------------------------


def test_every_non_agent_level_c_name_has_a_registered_copier() -> None:
    """THE FENCE. `SUBAGENT_CHILD_PATTERN` accepting a name says "this is expected
    under subagents/". For the agent-* files that is true because the sub-agent
    writer carries them; for any other alternative it is only true if a copier
    exists. Without this, accepting a name would silence its alert and copy
    nothing - the exact F6 shape ticket 38 exists to remove."""
    assert set(archive.SUBAGENT_CHILD_COPIERS) == sidecars.SUBAGENT_CHILD_DIRS
    for name in sidecars.SUBAGENT_CHILD_DIRS:
        assert sidecars.subagent_child_is_known(name), name
    missing = [fn for fn in archive.SUBAGENT_CHILD_COPIERS.values() if not hasattr(archive, fn)]
    assert missing == []


def test_the_level_c_pattern_has_no_bare_alternative_outside_the_named_dirs() -> None:
    """Every `^name$` alternative in the pattern must be one of the named dirs,
    so a new one cannot be added without joining the fenced set above."""
    import re

    pattern = sidecars.SUBAGENT_CHILD_PATTERN.pattern
    bare = set(re.findall(r"\^([A-Za-z0-9_.-]+)\$", pattern))
    assert bare == set(sidecars.SUBAGENT_CHILD_DIRS)


# ---------------------------------------------------------------------------
# (3) Hook and sweep copy both, byte-identical, no notice, source untouched
# ---------------------------------------------------------------------------


def test_the_hook_copies_both_byte_identical(ccw_env: dict[str, str], tmp_path: Path) -> None:
    archive_root = tmp_path / "archive"
    configure(ccw_env, archive_root)
    transcript = plant_session(ccw_env)
    rec = plant_record(ccw_env)
    pre = plant_precompact(ccw_env)
    fire_hook(ccw_env, transcript)
    folder = session_folder(archive_root)
    assert (folder / MODEL_CALLS / RECORD_NAME).read_bytes() == RECORD_V1
    assert (folder / PRECOMPACT).read_bytes() == PRE_V1
    assert notice(folder) is None
    assert rec.read_bytes() == RECORD_V1
    assert pre.read_bytes() == PRE_V1


def test_a_sweep_backfills_both(ccw_env: dict[str, str], tmp_path: Path) -> None:
    archive_root = tmp_path / "archive"
    configure(ccw_env, archive_root)
    transcript = plant_session(ccw_env)
    fire_hook(ccw_env, transcript)
    rec = plant_record(ccw_env)
    pre = plant_precompact(ccw_env)
    sweep(ccw_env)
    folder = session_folder(archive_root)
    assert (folder / MODEL_CALLS / RECORD_NAME).read_bytes() == RECORD_V1
    assert (folder / PRECOMPACT).read_bytes() == PRE_V1
    assert notice(folder) is None
    assert rec.read_bytes() == RECORD_V1
    assert pre.read_bytes() == PRE_V1


def test_a_dry_run_names_both_and_writes_nothing(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    archive_root = tmp_path / "archive"
    configure(ccw_env, archive_root)
    transcript = plant_session(ccw_env)
    fire_hook(ccw_env, transcript)
    plant_record(ccw_env)
    plant_precompact(ccw_env)
    out = sweep(ccw_env, "--dry-run")
    line = next(
        (ln for ln in out.splitlines() if f"would-archive-sidecars: {PARENT}.jsonl" in ln), ""
    )
    assert MODEL_CALLS in line and PRECOMPACT in line, out
    folder = session_folder(archive_root)
    assert not (folder / MODEL_CALLS).exists()
    assert not (folder / PRECOMPACT).exists()


# ---------------------------------------------------------------------------
# (4) and (9) The record never becomes a sub-agent
# ---------------------------------------------------------------------------


def test_model_calls_content_reads_as_a_subagent_by_content() -> None:
    """PINNED, not endorsed: `is_subagent` keys on agentId, and these lines carry
    one. Nothing routes this file to the sub-agent writer (the copier lands it
    under `model-calls/`, and no walker globs `.jsonl.record`), which the next
    test checks end to end."""
    assert archive.is_subagent(RECORD_V1) is True


def test_no_model_calls_subagent_folder_and_no_manifest_entry(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    archive_root = tmp_path / "archive"
    configure(ccw_env, archive_root)
    transcript = plant_session(ccw_env)
    subs = sidecar_root(ccw_env) / "subagents"
    subs.mkdir(parents=True)
    (subs / f"agent-{AGENT}.jsonl").write_bytes(
        subagent_session(agent_id=AGENT, parent_uuid=PARENT)
    )
    (subs / f"agent-{AGENT}.meta.json").write_bytes(subagent_meta())
    plant_record(ccw_env)
    fire_hook(ccw_env, transcript)
    sweep(ccw_env)
    folder = session_folder(archive_root)
    assert list(folder.glob(f"subagents/*{MODEL_CALLS}*")) == []
    assert len(list(folder.glob("subagents/*"))) == 1  # the real sub-agent only
    manifest = json.loads((folder / "manifest.json").read_text("utf-8"))
    names = json.dumps(manifest.get("subagents"))
    assert MODEL_CALLS not in names
    assert not folders_of(archive_root, MODEL_CALLS)


# ---------------------------------------------------------------------------
# (5) The record grows by appending
# ---------------------------------------------------------------------------


def test_an_appended_record_replaces_the_smaller_copy_silently(
    ccw_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fired = recorder(monkeypatch)
    archive_root = tmp_path / "archive"
    configure(ccw_env, archive_root)
    plant_session(ccw_env)
    plant_record(ccw_env, RECORD_V1)
    assert run_cli(["sweep", "--quiet"]).code == 0
    plant_record(ccw_env, RECORD_V2)
    assert run_cli(["sweep", "--quiet"]).code == 0
    folder = session_folder(archive_root)
    assert (folder / MODEL_CALLS / RECORD_NAME).read_bytes() == RECORD_V2
    assert notice(folder) is None
    assert fired == []


def test_a_record_that_changed_without_appending_is_kept_beside_the_first(
    ccw_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5: different bytes that are not an append are not ours to choose between."""
    fired = recorder(monkeypatch)
    archive_root = tmp_path / "archive"
    configure(ccw_env, archive_root)
    plant_session(ccw_env)
    plant_record(ccw_env, RECORD_V1)
    assert run_cli(["sweep", "--quiet"]).code == 0
    rewritten = model_call_lines(PARENT, 2, source="WebSearch")
    plant_record(ccw_env, rewritten)
    assert run_cli(["sweep", "--quiet"]).code == 0
    folder = session_folder(archive_root)
    assert (folder / MODEL_CALLS / RECORD_NAME).read_bytes() == RECORD_V1
    version = folder / MODEL_CALLS / version_name(RECORD_NAME, rewritten)
    assert version.read_bytes() == rewritten
    assert notice(folder) is None
    assert fired == []


def test_a_shorter_record_never_replaces_the_archived_one(tmp_path: Path) -> None:
    folder = tmp_path / "folder"
    folder.mkdir()
    source = tmp_path / "src" / MODEL_CALLS
    source.mkdir(parents=True)
    (source / RECORD_NAME).write_bytes(RECORD_V2)
    archive.copy_model_calls(folder, source)
    (source / RECORD_NAME).write_bytes(RECORD_V1)
    copied = archive.copy_model_calls(folder, source)
    assert (copied.written, copied.refused) == (1, ())
    assert (folder / MODEL_CALLS / RECORD_NAME).read_bytes() == RECORD_V2


# ---------------------------------------------------------------------------
# (6) The pending compaction: latest kept, every version kept
# ---------------------------------------------------------------------------


def test_every_version_of_the_pending_compaction_is_kept(
    ccw_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fired = recorder(monkeypatch)
    archive_root = tmp_path / "archive"
    configure(ccw_env, archive_root)
    plant_session(ccw_env)
    plant_precompact(ccw_env, PRE_V1)
    assert run_cli(["sweep", "--quiet"]).code == 0
    plant_precompact(ccw_env, PRE_V2)
    assert run_cli(["sweep", "--quiet"]).code == 0
    folder = session_folder(archive_root)
    assert (folder / PRECOMPACT).read_bytes() == PRE_V2
    history = sorted(p.read_bytes() for p in (folder / "precompact-history").iterdir())
    assert history == sorted([PRE_V1, PRE_V2])
    assert notice(folder) is None
    assert fired == []


def test_the_compaction_survives_its_source_going_away(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    """Claude Code removes the file once the compaction is applied."""
    archive_root = tmp_path / "archive"
    configure(ccw_env, archive_root)
    plant_session(ccw_env)
    pre = plant_precompact(ccw_env, PRE_V1)
    sweep(ccw_env)
    pre.unlink()
    sweep(ccw_env)
    folder = session_folder(archive_root)
    assert (folder / PRECOMPACT).read_bytes() == PRE_V1
    assert len(list((folder / "precompact-history").iterdir())) == 1


def test_a_half_written_compaction_is_skipped_until_it_parses(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    archive_root = tmp_path / "archive"
    configure(ccw_env, archive_root)
    plant_session(ccw_env)
    plant_precompact(ccw_env, PRE_V1[:10])
    sweep(ccw_env)
    folder = session_folder(archive_root)
    assert not (folder / PRECOMPACT).exists()
    assert not (folder / "precompact-history").exists()
    plant_precompact(ccw_env, PRE_V1)
    sweep(ccw_env)
    assert (folder / PRECOMPACT).read_bytes() == PRE_V1


def test_write_precompact_refuses_nothing_and_rewrites_nothing_unchanged(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "folder"
    folder.mkdir()
    assert archive.write_precompact(folder, PRE_V1) is True
    assert archive.write_precompact(folder, PRE_V1) is False
    assert archive.write_precompact(folder, b"not json") is False
    assert (folder / PRECOMPACT).read_bytes() == PRE_V1


# ---------------------------------------------------------------------------
# (7) and (8) Stranded dirs
# ---------------------------------------------------------------------------


def test_a_known_stranded_dir_brings_both_into_the_known_folder(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    """The transcript is in one project dir, its sidecar dir in another."""
    archive_root = tmp_path / "archive"
    configure(ccw_env, archive_root)
    plant_session(ccw_env)
    sweep(ccw_env)
    plant_record(ccw_env, encoded=ENCODED_2)
    plant_precompact(ccw_env, encoded=ENCODED_2)
    sweep(ccw_env)
    folder = session_folder(archive_root)
    assert (folder / MODEL_CALLS / RECORD_NAME).read_bytes() == RECORD_V1
    assert (folder / PRECOMPACT).read_bytes() == PRE_V1


def test_an_unknown_stranded_dir_is_mirrored_under_not_sessions_only(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    archive_root = tmp_path / "archive"
    configure(ccw_env, archive_root)
    plant_session(ccw_env)
    plant_record(ccw_env, uuid=OTHER, encoded=ENCODED_2)
    plant_precompact(ccw_env, uuid=OTHER, encoded=ENCODED_2)
    sweep(ccw_env)
    home = archive_root / "_not-sessions" / "stranded-sidecars" / OTHER
    assert (home / "subagents" / MODEL_CALLS / RECORD_NAME).read_bytes() == RECORD_V1
    assert (home / PRECOMPACT).read_bytes() == PRE_V1
    assert folders_of(archive_root, OTHER) == []
    assert folders_of(archive_root, MODEL_CALLS) == []


# ---------------------------------------------------------------------------
# (10) and (11) One alert per name, across sessions
# ---------------------------------------------------------------------------


def test_two_sessions_with_the_same_new_name_raise_one_alert(
    ccw_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fired = recorder(monkeypatch)
    archive_root = tmp_path / "archive"
    configure(ccw_env, archive_root)
    for uuid in (PARENT, OTHER):
        plant_session(ccw_env, uuid)
        (sidecar_root(ccw_env, uuid) / "zzz-probe").mkdir(parents=True)
    assert run_cli(["sweep", "--quiet"]).code == 0
    assert len(fired) == 1, fired
    assert "zzz-probe" in fired[0]
    # Both sessions still get their own notice: the record is per folder.
    for uuid in (PARENT, OTHER):
        body = notice(session_folder(archive_root, uuid))
        assert body is not None and body["unarchived"] == ["zzz-probe"]


def test_the_audit_log_keeps_one_line_per_session(
    ccw_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dedup is on the interruption only. The audit log still says what
    happened in each session, in today's wording."""
    recorder(monkeypatch)
    archive_root = tmp_path / "archive"
    configure(ccw_env, archive_root)
    for uuid in (PARENT, OTHER):
        plant_session(ccw_env, uuid)
        (sidecar_root(ccw_env, uuid) / "zzz-probe").mkdir(parents=True)
    assert run_cli(["sweep", "--quiet"]).code == 0
    log = warehouse_root(ccw_env) / "logs" / "capture.jsonl"
    rows = [json.loads(ln) for ln in log.read_text("utf-8").splitlines() if ln.strip()]
    hits = [r for r in rows if r.get("status") == "unarchived-sibling"]
    assert sorted(str(r["message"]) for r in hits) == sorted(
        f"unarchived sibling(s) beside {u[:8]}: zzz-probe" for u in (PARENT, OTHER)
    )


def test_a_name_that_stays_does_not_re_alert_when_another_leaves(
    ccw_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fired = recorder(monkeypatch)
    archive_root = tmp_path / "archive"
    configure(ccw_env, archive_root)
    plant_session(ccw_env)
    (sidecar_root(ccw_env) / "zzz-probe").mkdir(parents=True)
    (sidecar_root(ccw_env) / "yyy-probe").mkdir(parents=True)
    assert run_cli(["sweep", "--quiet"]).code == 0
    assert len(fired) == 1
    (sidecar_root(ccw_env) / "yyy-probe").rmdir()
    fired.clear()
    assert run_cli(["sweep", "--quiet"]).code == 0
    assert fired == []
    body = notice(session_folder(archive_root))
    assert body is not None and body["unarchived"] == ["zzz-probe"]


def test_a_second_new_name_still_alerts(
    ccw_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The control for the dedup: it must not swallow a genuinely new name."""
    fired = recorder(monkeypatch)
    archive_root = tmp_path / "archive"
    configure(ccw_env, archive_root)
    plant_session(ccw_env)
    (sidecar_root(ccw_env) / "zzz-probe").mkdir(parents=True)
    assert run_cli(["sweep", "--quiet"]).code == 0
    (sidecar_root(ccw_env) / "yyy-probe").mkdir(parents=True)
    fired.clear()
    assert run_cli(["sweep", "--quiet"]).code == 0
    assert len(fired) == 1 and "yyy-probe" in fired[0]
    assert "zzz-probe" not in fired[0]


# ---------------------------------------------------------------------------
# (12) Old notices naming these files clear on the next sweep, silently
# ---------------------------------------------------------------------------


def test_an_old_model_calls_notice_clears_silently(
    ccw_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fired = recorder(monkeypatch)
    archive_root = tmp_path / "archive"
    configure(ccw_env, archive_root)
    plant_session(ccw_env)
    sweep(ccw_env)
    folder = session_folder(archive_root)
    (folder / "sidecars.json").write_text(
        json.dumps({
            "schema": 1, "refused": [], "unarchived": [PRECOMPACT],
            "unknown_inside_subagents": [MODEL_CALLS],
        }, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    plant_record(ccw_env)
    plant_precompact(ccw_env)
    assert run_cli(["sweep", "--quiet"]).code == 0
    body = notice(folder)
    assert body == {
        "schema": 1, "refused": [], "unarchived": [], "unknown_inside_subagents": [],
    }
    assert fired == []


# ---------------------------------------------------------------------------
# A session filed under 2 labels
# ---------------------------------------------------------------------------


def test_every_label_folder_of_a_session_gets_the_copies_and_the_notice(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    archive_root = tmp_path / "archive"
    configure(ccw_env, archive_root)
    write_transcript(
        ccw_env, basic_session(session_id=PARENT, cwd="/home/alice/projects/widget"),
        session_id=PARENT, encoded_dir=ENCODED,
    )
    write_transcript(
        ccw_env,
        basic_session(
            session_id=PARENT, cwd="/home/alice/projects/gadget", prompt="Another prompt here"
        ),
        session_id=PARENT, encoded_dir=ENCODED_2,
    )
    sweep(ccw_env)
    folders = folders_of(archive_root)
    assert len(folders) == 2, folders
    plant_record(ccw_env)
    (sidecar_root(ccw_env) / "zzz-probe").mkdir()
    sweep(ccw_env)
    for folder in folders:
        assert (folder / MODEL_CALLS / RECORD_NAME).read_bytes() == RECORD_V1, folder
        body = notice(folder)
        assert body is not None and body["unarchived"] == ["zzz-probe"], folder


# ---------------------------------------------------------------------------
# Starter's additions: verify stays clean, nothing re-renders, share never ships them
# ---------------------------------------------------------------------------


def test_the_new_children_keep_the_folder_verified_and_current(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    archive_root = tmp_path / "archive"
    configure(ccw_env, archive_root)
    plant_session(ccw_env)
    sweep(ccw_env)
    folder = session_folder(archive_root)
    manifest = folder / "manifest.json"
    before = manifest.read_bytes(), manifest.stat().st_mtime_ns
    plant_record(ccw_env)
    plant_precompact(ccw_env, PRE_V1)
    sweep(ccw_env)
    plant_precompact(ccw_env, PRE_V2)
    sweep(ccw_env)
    assert (folder / "precompact-history").is_dir()
    assert archive.verify_folder(folder, ZONE) == []
    assert (manifest.read_bytes(), manifest.stat().st_mtime_ns) == before
    verify = run_ccw(["archive", "--to", str(archive_root), "--verify"], ccw_env)
    assert verify.code == 0, verify.out + verify.err


def test_share_never_ships_either_file(ccw_env: dict[str, str], tmp_path: Path) -> None:
    """`ccw share` renders a redacted copy from the payload; it does not mirror the
    folder. Both files hold conversation text, so this pins that they stay out."""
    archive_root = tmp_path / "archive"
    configure(ccw_env, archive_root)
    plant_session(ccw_env)
    plant_record(ccw_env)
    plant_precompact(ccw_env)
    sweep(ccw_env)
    out = tmp_path / "bundle"
    result = run_ccw(["share", f"s:{_short(ccw_env)}", "--out", str(out)], ccw_env)
    assert result.code == 0, result.err + result.out
    shipped = [p for p in out.rglob("*") if p.is_file()]
    assert shipped, "share wrote nothing"
    for path in shipped:
        assert path.name not in {PRECOMPACT, RECORD_NAME}, path
        assert MODEL_CALLS not in path.parts and "precompact-history" not in path.parts, path
        data = path.read_bytes()
        assert b"PRECOMPACTSUMMARY" not in data, path
        assert b"MODELCALLPROMPT" not in data, path


def _short(env: dict[str, str]) -> str:
    from conftest import catalog_rows

    rows = catalog_rows(env, "SELECT short FROM session")
    assert rows, "fixture stored nothing"
    return str(tuple(rows[0])[0])  # type: ignore[index]


# ---------------------------------------------------------------------------
# Found by the independent review (9 Dec 2026)
# ---------------------------------------------------------------------------


def _log_rows(env: dict[str, str]) -> list[dict[str, object]]:
    log = warehouse_root(env) / "logs" / "capture.jsonl"
    if not log.is_file():
        return []
    return [json.loads(ln) for ln in log.read_text("utf-8").splitlines() if ln.strip()]


def test_a_refused_record_logs_one_clean_audit_line(
    ccw_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The name once came out doubled: `model-calls/model-calls/calls.jsonl.record`."""
    recorder(monkeypatch)
    archive_root = tmp_path / "archive"
    configure(ccw_env, archive_root)
    plant_session(ccw_env)
    plant_record(ccw_env, RECORD_V1)
    assert run_cli(["sweep", "--quiet"]).code == 0
    rewritten = model_call_lines(PARENT, 2, source="WebSearch")
    plant_record(ccw_env, rewritten)
    block_version(session_folder(archive_root) / MODEL_CALLS / RECORD_NAME, rewritten)
    assert run_cli(["sweep", "--quiet"]).code == 0
    refused = [r for r in _log_rows(ccw_env) if r.get("status") == "refused"]
    assert [r["message"] for r in refused] == [f"refused sidecar {MODEL_CALLS}/{RECORD_NAME}"]


def test_a_name_seen_while_alerts_are_off_still_alerts_once_they_are_on(
    ccw_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fired = recorder(monkeypatch, alerts_on=False)
    archive_root = tmp_path / "archive"
    configure(ccw_env, archive_root)
    plant_session(ccw_env)
    (sidecar_root(ccw_env) / "zzz-probe").mkdir(parents=True)
    assert run_cli(["sweep", "--quiet"]).code == 0
    assert not (warehouse_root(ccw_env) / "sidecar-alerted.json").exists()
    plant_session(ccw_env, OTHER)
    (sidecar_root(ccw_env, OTHER) / "zzz-probe").mkdir(parents=True)
    monkeypatch.setenv("CCW_DESKTOP_ALERTS", "1")
    fired.clear()
    assert run_cli(["sweep", "--quiet"]).code == 0
    assert len(fired) == 1 and "zzz-probe" in fired[0]


def test_a_jsonl_inside_model_calls_never_becomes_a_subagent(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    """Today the file is `.jsonl.record`, which no walker globs. If Claude Code
    drops the `.record`, its lines still carry agentId "model-calls"; neither the
    hook's nor the sweep's sub-agent walk may file it."""
    archive_root = tmp_path / "archive"
    configure(ccw_env, archive_root)
    transcript = plant_session(ccw_env)
    calls = sidecar_root(ccw_env) / "subagents" / MODEL_CALLS
    calls.mkdir(parents=True)
    (calls / "calls.jsonl").write_bytes(RECORD_V1)
    fire_hook(ccw_env, transcript)
    sweep(ccw_env)
    folder = session_folder(archive_root)
    assert list(folder.glob("subagents/*")) == []
    assert (folder / MODEL_CALLS / "calls.jsonl").read_bytes() == RECORD_V1
    assert not folders_of(archive_root, MODEL_CALLS)


def test_a_known_stranded_dir_still_reports_its_copies_when_one_is_refused(
    tmp_path: Path,
) -> None:
    """A refusal in the new copier must not hide the tool result written in the
    same pass, or the post-sweep build never hears the folder changed."""
    from cc_warehouse import sweep as sweep_module

    folder = tmp_path / "archive" / "widget" / f"2026-05-07_{PARENT}"
    (folder / MODEL_CALLS).mkdir(parents=True)
    (folder / MODEL_CALLS / RECORD_NAME).write_bytes(RECORD_V2)
    block_version(folder / MODEL_CALLS / RECORD_NAME, RECORD_V1)
    stranded = tmp_path / "src" / PARENT
    (stranded / "tool-results").mkdir(parents=True)
    (stranded / "tool-results" / "a.txt").write_bytes(b"tool output")
    (stranded / "subagents" / MODEL_CALLS).mkdir(parents=True)
    (stranded / "subagents" / MODEL_CALLS / RECORD_NAME).write_bytes(RECORD_V1)
    outcome = sweep_module._archive_one_stranded(  # pyright: ignore[reportPrivateUsage]
        tmp_path / "archive", stranded, {PARENT: folder}
    )
    assert outcome is not None
    assert outcome.action == "archived-sidecars"
    assert f"{MODEL_CALLS}/{RECORD_NAME}" in (outcome.detail or "")
    assert (folder / "tool-results" / "a.txt").read_bytes() == b"tool output"
