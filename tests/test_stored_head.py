"""Oracle tests: with no vault, only a version whose bytes are stored is the head.

Record #11437 (ruling: the principal, 17 Dec 2026, option A: "Only a version
whose bytes are stored can become current"). Measured live the same day: a tool
trimmed about 4,600 transcripts in place. Each trimmed copy is a new hash with
the SAME last_ts and fewer bytes than the copy already archived. The archive
keeps the larger one (replace-if-larger) and, with `keep_objects = false`,
nothing else holds the trimmed bytes; yet head selection broke the last_ts tie
on the newest insert, so 4,551 sessions had a head no reader could serve, and
every one failed the post-sweep build.

The rule under test: with `keep_objects = false` a head is chosen among the rows
the archive holds. With the vault on, every row's bytes are stored, so head
selection is exactly what it was.
"""

import hashlib
import json
from pathlib import Path

import pytest

from cc_warehouse import archive, build, capture, catalog, share, sweep
from cc_warehouse.config import Config, load_config
from cc_warehouse.reports import BatchReport
from conftest import (
    catalog_rows,
    entry,
    jsonl,
    mark_archive,
    run_cli,
    warehouse_root,
    write_transcript,
)

ZONE = "UTC"
CWD = "/home/alice/projects/widget"
UUID = "c0ffee00-1111-4222-8333-444444444444"
T1 = "2026-05-07T03:47:45.000Z"
T2 = "2026-05-07T03:47:50.000Z"
T3 = "2026-05-07T04:10:05.000Z"


def _session(reply: str, *, first: str = T1, last: str = T2, cwd: str = CWD) -> bytes:
    return jsonl(
        entry("user", "Please fix the widget", first, session_id=UUID, cwd=cwd),
        entry("assistant", [{"type": "text", "text": reply}], last, session_id=UUID, cwd=cwd),
    )


FULL = _session("Fixed. " + "The long explanation. " * 20)
TRIMMED = _session("Fixed.")
GROWN = FULL + jsonl(
    entry("user", "And the gadget too", T3, session_id=UUID, cwd=CWD),
)


def _configure(env: dict[str, str], tmp_path: Path, *, keep_objects: bool) -> Config:
    archive_root = tmp_path / "archive"
    cfg = Path(env["HOME"]) / ".config" / "cc-warehouse"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "config.toml").write_text(
        f'root = "{warehouse_root(env)}"\n'
        f'archive_timezone = "{ZONE}"\n'
        f'archive_root = "{archive_root}"\n'
        f"keep_objects = {'true' if keep_objects else 'false'}\n"
        "keep_projections = false\n",
        encoding="utf-8",
    )
    mark_archive(archive_root, ZONE)
    return load_config()


def _capture(env: dict[str, str], config: Config, data: bytes, cwd: str = CWD) -> str:
    transcript = write_transcript(env, data, session_id=UUID, name=f"{UUID}.jsonl")
    result = capture.capture_transcript(config, transcript, session_id=UUID, cwd=cwd)
    assert result.action == "stored", result
    return result.short


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _actions(report: BatchReport) -> list[str]:
    return sorted(outcome.action for outcome in report.outcomes)


def _head(config: Config) -> str:
    conn = catalog.open_catalog(config.root)
    try:
        heads = build._heads(conn, True, config)  # pyright: ignore[reportPrivateUsage]
    finally:
        conn.close()
    assert len(heads) == 1, heads
    return heads[0].hash


def _folder(config: Config) -> Path:
    assert config.archive_root is not None
    folders = list(archive.walk_folders(config.archive_root))
    assert len(folders) == 1, folders
    return folders[0]


def test_a_trimmed_copy_does_not_fail_the_build(ccw_env: dict[str, str], tmp_path: Path) -> None:
    """The live incident: full copy rendered, trimmed copy captured, build runs."""
    config = _configure(ccw_env, tmp_path, keep_objects=False)
    _capture(ccw_env, config, FULL)
    assert _actions(build.build(config)) == ["built"]
    _capture(ccw_env, config, TRIMMED)

    report = build.build(config)

    assert report.failures == (), report.failures
    assert _actions(report) == ["unchanged"]
    assert _head(config) == _sha(FULL)
    folder = _folder(config)
    assert (folder / f"{UUID}.jsonl").read_bytes() == FULL
    assert json.loads((folder / "manifest.json").read_text())["source_hash"] == _sha(FULL)


def test_the_restored_head_is_built_not_called_superseded(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    """The mid-run re-check asks the same rule as the snapshot: a head that was
    never rendered is built, not skipped as replaced by the trimmed row."""
    config = _configure(ccw_env, tmp_path, keep_objects=False)
    _capture(ccw_env, config, FULL)
    _capture(ccw_env, config, TRIMMED)

    assert _actions(build.build(config)) == ["built"]
    assert _actions(build.build(config, rebuild=True)) == ["built"]


def test_the_trimmed_row_stays_in_the_catalog_as_history(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    config = _configure(ccw_env, tmp_path, keep_objects=False)
    _capture(ccw_env, config, FULL)
    _capture(ccw_env, config, TRIMMED)
    build.build(config)
    rows = catalog_rows(ccw_env, "SELECT hash, supersedes FROM session ORDER BY rowid")
    assert [tuple(r) for r in rows] == [  # type: ignore[arg-type]
        (_sha(FULL), None),
        (_sha(TRIMMED), _sha(FULL)),
    ]


def test_the_same_holds_when_the_smaller_copy_came_first(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    """The larger copy replaces the smaller one's bytes, whatever the order."""
    config = _configure(ccw_env, tmp_path, keep_objects=False)
    _capture(ccw_env, config, TRIMMED)
    _capture(ccw_env, config, FULL)
    assert _head(config) == _sha(FULL)
    assert build.build(config).failures == ()


def test_a_smaller_copy_with_a_later_last_ts_is_not_the_head(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    """Not only a tie: the archive refuses any smaller copy, so a later last_ts
    cannot make bytes nobody holds current either."""
    config = _configure(ccw_env, tmp_path, keep_objects=False)
    _capture(ccw_env, config, FULL)
    _capture(ccw_env, config, _session("Fixed.", last=T3))
    assert _head(config) == _sha(FULL)
    assert build.build(config).failures == ()


def test_a_smaller_copy_that_took_the_place_is_the_head(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    """The archive takes a smaller copy that has every line of the held one, account-owner
    lines aside, and more. The ranking went by size alone, so the head was the copy that
    was gone, and the build failed on it every night (26 Dec 2026, before any release)."""
    config = _configure(ccw_env, tmp_path, keep_objects=False)
    owners = b"".join(
        json.dumps(
            {
                "type": "session-owner",
                "sessionId": UUID,
                "accountUuid": f"account-{n}" * 20,
                "organizationUuid": "organisation",
            }
        ).encode()
        + b"\n"
        for n in range(3)
    )
    _capture(ccw_env, config, FULL + owners)
    assert _actions(build.build(config)) == ["built"]
    assert len(GROWN) < len(FULL + owners)
    _capture(ccw_env, config, GROWN)

    report = build.build(config)
    assert report.failures == (), report.failures
    assert _head(config) == _sha(GROWN)
    manifest = json.loads((_folder(config) / "manifest.json").read_text())
    assert manifest["source_hash"] == _sha(GROWN)

    _capture(ccw_env, config, FULL)  # trimmed, nothing new: refused
    assert _head(config) == _sha(GROWN)
    longer = GROWN + jsonl(
        entry("user", "And then " + "a lot more " * 200, T3, session_id=UUID, cwd=CWD)
    )
    assert len(longer) > len(FULL + owners)
    _capture(ccw_env, config, longer)  # the larger copy wins again
    assert _head(config) == _sha(longer)
    assert build.build(config).failures == ()


def test_an_equal_size_copy_is_refused_so_the_first_stays_head(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    config = _configure(ccw_env, tmp_path, keep_objects=False)
    first, second = _session("Fixed A."), _session("Fixed B.")
    assert len(first) == len(second)
    _capture(ccw_env, config, first)
    _capture(ccw_env, config, second)
    assert (_folder(config) / f"{UUID}.jsonl").read_bytes() == first
    assert _head(config) == _sha(first)
    assert build.build(config).failures == ()


def test_growth_still_becomes_the_head(ccw_env: dict[str, str], tmp_path: Path) -> None:
    config = _configure(ccw_env, tmp_path, keep_objects=False)
    for data in (FULL, TRIMMED, GROWN):
        _capture(ccw_env, config, data)
    assert _head(config) == _sha(GROWN)
    assert _actions(build.build(config)) == ["built"]


def test_two_folders_for_one_session_keep_the_newest_stored_one(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    """A copy that starts at another moment is filed in its own folder, so both
    are stored, and recency decides between them as before, not size."""
    config = _configure(ccw_env, tmp_path, keep_objects=False)
    later = _session("Short.", first=T2, last=T3)
    assert len(later) < len(FULL)
    _capture(ccw_env, config, FULL)
    _capture(ccw_env, config, later)
    assert _head(config) == _sha(later)
    assert build.build(config).failures == ()


@pytest.mark.parametrize(
    "keep_objects", [True, False], ids=["vault", "no-vault"]
)
def test_every_reader_names_the_same_head(
    ccw_env: dict[str, str], tmp_path: Path, keep_objects: bool
) -> None:
    """build, sweep's two queries, share and `render --session` agree (R9). With
    the vault on the trimmed copy IS stored, so it stays the head, unchanged."""
    config = _configure(ccw_env, tmp_path, keep_objects=keep_objects)
    shorts = {FULL: _capture(ccw_env, config, FULL), TRIMMED: _capture(ccw_env, config, TRIMMED)}
    want, other = (TRIMMED, FULL) if keep_objects else (FULL, TRIMMED)

    assert _head(config) == _sha(want)
    assert list(sweep._multi_version_heads(config)) == [_sha(want)]  # pyright: ignore[reportPrivateUsage]
    assert list(sweep._all_heads(config)) == [_sha(want)]  # pyright: ignore[reportPrivateUsage]
    conn = catalog.open_catalog(config.root)
    try:
        assert build.head_for_short(conn, shorts[other], config) is None
        head = build.head_for_short(conn, shorts[want], config)
        windowed = build.heads_for_window(conn, lambda _ts: True, config)
    finally:
        conn.close()
    assert head is not None and head.hash == _sha(want)
    assert [h.hash for h in windowed] == [_sha(want)]
    resolved, skipped = share._resolve(  # pyright: ignore[reportPrivateUsage]
        config, (f"s:{shorts[want]}", f"s:{shorts[other]}")
    )
    assert [r.hash for r in resolved] == [_sha(want)]
    assert skipped == [f"s:{shorts[other]}"]
    assert build.build(config).failures == ()


def test_render_session_serves_the_stored_copy_and_skips_the_trimmed_one(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    config = _configure(ccw_env, tmp_path, keep_objects=False)
    full, trimmed = _capture(ccw_env, config, FULL), _capture(ccw_env, config, TRIMMED)
    assert run_cli(["render", "--session", f"s:{trimmed}"]).code == 0
    assert not (_folder(config) / "manifest.json").exists()
    assert run_cli(["render", "--session", f"s:{full}"]).code == 0
    manifest = json.loads((_folder(config) / "manifest.json").read_text())
    assert manifest["source_hash"] == _sha(FULL)
    assert "replace_refused" not in manifest


def test_repair_renders_the_stored_copy_when_a_trimmed_one_is_newer(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    """Repair used to render the newest-captured short, which is now a no-op."""
    config = _configure(ccw_env, tmp_path, keep_objects=False)
    _capture(ccw_env, config, FULL)
    build.build(config)
    _capture(ccw_env, config, TRIMMED)
    folder = _folder(config)
    (folder / "transcript.md").unlink()

    result = run_cli(["repair"])

    assert result.code == 0, result.err
    assert (folder / "transcript.md").is_file()


def test_search_falls_back_to_the_stored_copys_key(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    from cc_warehouse import search

    config = _configure(ccw_env, tmp_path, keep_objects=False)
    full = _capture(ccw_env, config, FULL)
    _capture(ccw_env, config, TRIMMED)
    keys = search._CatalogKeys(config)  # pyright: ignore[reportPrivateUsage]
    try:
        assert keys.key("0" * 64, UUID) == full
    finally:
        keys.close()


JOURNAL = (
    json.dumps({"type": "launched", "inputSha256": "aa"})
    + "\n"
    + json.dumps({"type": "result", "agentId": "a1", "sessionId": UUID, "text": "ok"})
    + "\n"
).encode()


@pytest.mark.parametrize("keep_objects", [True, False])
@pytest.mark.parametrize("journal_first", [True, False])
def test_an_undated_payload_never_outranks_the_real_session(
    ccw_env: dict[str, str], tmp_path: Path, keep_objects: bool, journal_first: bool
) -> None:
    """A workflow journal carries the session's id and no timestamp. Its capture
    time is later than the session's last entry, and that made it the head."""
    config = _configure(ccw_env, tmp_path, keep_objects=keep_objects)
    steps = [(FULL, CWD), (JOURNAL, "/home/alice/projects/wf_1")]
    for data, cwd in reversed(steps) if journal_first else steps:
        _capture(ccw_env, config, data, cwd)
    assert _head(config) == _sha(FULL)
    conn = catalog.open_catalog(config.root)
    try:
        assert catalog.latest_version(conn, UUID) == _sha(FULL)
    finally:
        conn.close()


def test_a_session_with_only_undated_payloads_still_has_a_head(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    config = _configure(ccw_env, tmp_path, keep_objects=False)
    _capture(ccw_env, config, JOURNAL)
    assert _head(config) == _sha(JOURNAL)


@pytest.mark.parametrize("one_session", [False, True])
def test_the_ranking_never_looks_events_up_per_row(tmp_path: Path, one_session: bool) -> None:
    """Without the index a writer adds, a lookup per row made `ccw doctor` run for minutes
    on a real catalog (26 Dec 2026). The events must be read once, index or not."""
    config = Config(root=tmp_path, archive_root=tmp_path / "archive", keep_objects=False)
    conn = catalog.open_catalog(tmp_path)
    conn.execute("DROP INDEX idx_event_took_place")
    plan = conn.execute(
        "EXPLAIN QUERY PLAN "
        + build.head_rank_cte(config, one_session=one_session)
        + "SELECT short FROM ranked WHERE rn = 1",
        ("x",) if one_session else (),
    ).fetchall()
    assert plan
    assert not [row for row in plan if "CORRELATED" in str(row[-1])]
