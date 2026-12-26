"""What doctor counts and samples: every folder the sweep walks (#1709), a file cataloged
by its hash (#1688), and a resumed old session's folder (#1674)."""

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cc_warehouse import doctor, status
from cc_warehouse.config import Config, load_config
from conftest import entry, jsonl, mark_archive, run_cli, warehouse_root, write_transcript

ZONE = "UTC"
OLD = "aaaaaaaa-1111-4222-8333-444444444444"
CWD = "/home/alice/projects/widget"


def _setup(env: dict[str, str], tmp_path: Path) -> tuple[Config, Path]:
    archive_root, other = tmp_path / "archive", tmp_path / ".claude_v2" / "projects"
    cfg = Path(env["HOME"]) / ".config" / "cc-warehouse"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "config.toml").write_text(
        f'root = "{warehouse_root(env)}"\narchive_root = "{archive_root}"\n'
        f'archive_timezone = "{ZONE}"\nextra_sources = ["{other}"]\n',
        encoding="utf-8",
    )
    mark_archive(archive_root, ZONE)
    return load_config(), other


def _said(text: str, moment: datetime, session: str) -> bytes:
    stamp = moment.isoformat().replace("+00:00", "Z")
    return jsonl(
        entry("user", text, stamp, session_id=session, cwd=CWD),
        entry("assistant", "Done.", stamp, session_id=session, cwd=CWD),
    )


def _check(config: Config, env: dict[str, str], name: str) -> doctor.Check:
    report = doctor.diagnose(config, home=Path(env["HOME"]))
    return next(one for one in report.checks if one.name == name)


def test_a_session_missed_in_an_extra_folder_is_counted(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    config, other = _setup(ccw_env, tmp_path)
    (other / "-widget").mkdir(parents=True)
    (other / "-widget" / f"{OLD}.jsonl").write_bytes(_said("hi", datetime.now(UTC), OLD))

    assert status.uncaptured_gap(config).sessions == 1
    detail = _check(config, ccw_env, "uncaptured").detail
    assert detail.startswith("Uncaptured: 1 session")
    assert "1 more folder" in detail
    # A named source is that folder and no other.
    assert status.uncaptured_gap(config, tmp_path / "empty").sessions == 0

    assert run_cli(["sweep"]).code == 0
    assert _check(config, ccw_env, "uncaptured").detail.startswith("Uncaptured: 0 session")


def test_a_file_cataloged_by_its_hash_is_no_dispatch_gap(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    config, _other = _setup(ccw_env, tmp_path)
    ended = datetime.now(UTC) - timedelta(hours=1)
    logs = Path(ccw_env["HOME"]) / ".claude" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "ccw-hook.log").write_text(
        json.dumps({"ts": ended.isoformat(), "session": "x", "status": "started"}) + "\n"
    )
    write_transcript(ccw_env, _said("hi", ended, OLD), name="armC.jsonl")
    assert "armC" in _check(config, ccw_env, "dispatch").detail
    assert run_cli(["sweep"]).code == 0
    assert _check(config, ccw_env, "dispatch").ok


def test_a_resumed_old_session_is_in_the_sample(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    config, _other = _setup(ccw_env, tmp_path)
    start = datetime(2026, 1, 5, tzinfo=UTC)
    write_transcript(ccw_env, _said("the old one", start, OLD), name=f"{OLD}.jsonl")
    for n in range(3):
        one = f"bbbbbbbb-1111-4222-8333-44444444444{n}"
        write_transcript(
            ccw_env, _said(f"later {n}", start + timedelta(days=9 + n), one), name=f"{one}.jsonl"
        )
    assert run_cli(["sweep"]).code == 0
    with sqlite3.connect(config.root / "catalog.sqlite") as conn:
        conn.execute("UPDATE session SET captured_at = first_ts WHERE session_uuid != ?", (OLD,))
    index = doctor._catalog_index(config, 2)  # pyright: ignore[reportPrivateUsage]
    assert OLD in str(index.recent[0].folder)
