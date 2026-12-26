"""Oracle tests: `ccw holds` says yes only to what it has just read and matched
(#11586). A caller changes the source file after a yes, so every doubt is a no."""

import json
import os
from pathlib import Path

import pytest
from test_project_memory_skip import ENCODED, UUID_A, configure, put, session
from test_uuidless_sessions import uuidless

from cc_warehouse import owner_lines, store
from conftest import (
    CliResult,
    run_cli,
    subagent_session,
    tree_snapshot,
    write_transcript,
)

UUID_B = "bbbbbbbb-1111-4111-8111-bbbbbbbbbbbb"
ELSEWHERE = "cccccccc-1111-4111-8111-cccccccccccc"


def line(path: Path) -> str:
    return f"{store.sha256_hex(path.read_bytes())}\t{path}"


def ask(*lines: str) -> CliResult:
    return run_cli(["holds"], stdin="".join(f"{one}\n" for one in lines))


@pytest.fixture()
def root(ccw_env: dict[str, str], tmp_path: Path) -> Path:
    configure(ccw_env, tmp_path / "archive", keep_objects=False)
    return tmp_path / "archive"


def swept(env: dict[str, str]) -> Path:
    path = write_transcript(env, session(UUID_A), session_id=UUID_A)
    assert run_cli(["sweep", "--quiet"]).code == 0
    return path


def archived(root: Path, name: str) -> Path:
    (path,) = (p for p in root.rglob(name) if "_not-sessions" not in p.parts)
    return path


def test_a_held_session_comes_back_word_for_word(ccw_env: dict[str, str], root: Path) -> None:
    source = swept(ccw_env)
    result = ask(line(source))
    assert (result.code, result.out) == (0, line(source) + "\n")
    assert "1 of 1 held" in result.err


def test_each_kind_of_transcript_is_found(ccw_env: dict[str, str], root: Path) -> None:
    """A sub-agent, one whose parent is gone, a session filed under the id in its
    content and not its file name, and one with no id at all."""
    parent = write_transcript(ccw_env, session(UUID_A), session_id=UUID_A)
    sources = [
        parent,
        put(ccw_env, f"{ENCODED}/{UUID_A}/subagents/agent-a1.jsonl",
            subagent_session(agent_id="a1", parent_uuid=UUID_A)),
        put(ccw_env, f"{ENCODED}/{ELSEWHERE}/subagents/agent-a2.jsonl",
            subagent_session(agent_id="a2", parent_uuid=ELSEWHERE)),
        put(ccw_env, f"{ENCODED}/{ELSEWHERE}.jsonl", session(UUID_B)),
        put(ccw_env, f"{ENCODED}/dddddddd-1111-4111-8111-dddddddddddd.jsonl",
            uuidless()),
    ]
    assert run_cli(["sweep", "--quiet"]).code == 0
    result = ask(*(line(s) for s in sources))
    assert result.out.splitlines() == [line(s) for s in sources], result.err


def test_a_damaged_copy_is_never_a_yes(ccw_env: dict[str, str], root: Path) -> None:
    """Right name, right size, right manifest, wrong bytes: the 25 Dec 2026 shape."""
    source = swept(ccw_env)
    copy = archived(root, f"{UUID_A}.jsonl")
    data = copy.read_bytes()
    copy.write_bytes(data[:50] + b"\0" * 20 + data[70:])
    result = ask(line(source))
    assert (result.code, result.out) == (0, "")
    assert "1 not in the archive" in result.err


def test_a_source_that_moved_on_is_never_a_yes(ccw_env: dict[str, str], root: Path) -> None:
    """The archive holds what the caller hashed, but the file has grown since."""
    source = swept(ccw_env)
    asked = line(source)
    source.write_bytes(source.read_bytes() + b'{"type":"x"}\n')
    result = ask(asked)
    assert (result.code, result.out) == (0, "")
    assert "does not match its sum" in result.err


def test_a_session_the_archive_never_saw_is_a_no(ccw_env: dict[str, str], root: Path) -> None:
    swept(ccw_env)
    new = put(ccw_env, f"{ENCODED}/{UUID_B}.jsonl", session(UUID_B))
    assert ask(line(new)).out == ""


def test_trouble_is_named_and_the_other_lines_still_answered(
    ccw_env: dict[str, str], root: Path
) -> None:
    source = swept(ccw_env)
    gone = f"{'0' * 64}\t{source.parent / 'gone.jsonl'}"
    result = ask("no tab here", gone, "", line(source))
    assert (result.code, result.out) == (1, line(source) + "\n")
    assert "no tab here" in result.err and "gone.jsonl" in result.err
    assert "1 of 3 held, 2 error" in result.err


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
def test_an_unreadable_copy_is_an_error_not_a_no(ccw_env: dict[str, str], root: Path) -> None:
    source = swept(ccw_env)
    copy = archived(root, f"{UUID_A}.jsonl")
    copy.chmod(0)
    try:
        result = ask(line(source))
    finally:
        copy.chmod(0o600)
    assert (result.code, result.out) == (1, "")
    assert "archived copy unreadable" in result.err


def test_an_archive_that_cannot_prove_itself_answers_nothing(
    ccw_env: dict[str, str], root: Path
) -> None:
    source = swept(ccw_env)
    (root / "_archive-root.json").rename(root.parent / "marker")
    result = ask(line(source))
    assert (result.code, result.out) == (2, "")


def test_it_writes_nothing(ccw_env: dict[str, str], root: Path) -> None:
    source = swept(ccw_env)
    home = Path(ccw_env["HOME"])
    before = (tree_snapshot(root), tree_snapshot(home), tree_snapshot(Path(ccw_env["CCW_ROOT"])))
    ask(line(source), "junk")
    after = (tree_snapshot(root), tree_snapshot(home), tree_snapshot(Path(ccw_env["CCW_ROOT"])))
    assert after == before


# ---------------------------------------------------------------------------
# --allow-missing-owner-lines (Gavin, cc-warehouse 4c89dd3f Q2: A)
# ---------------------------------------------------------------------------

FLAG = "--allow-missing-owner-lines"


def owner(**more: object) -> bytes:
    fields: dict[str, object] = {
        "type": "session-owner", "accountUuid": "acc-1", "organizationUuid": "org-1",
        "via": "oauth", "sessionId": UUID_A,
    }
    fields.update(more)
    return json.dumps({k: v for k, v in fields.items() if v is not None}).encode() + b"\n"


def test_a_trimmed_session_is_a_yes_only_when_asked_for(
    ccw_env: dict[str, str], root: Path
) -> None:
    whole = session(UUID_A)
    first, rest = whole.split(b"\n", 1)
    held = first + b"\n" + owner() + rest + owner(via=None)
    source = write_transcript(ccw_env, held, session_id=UUID_A)
    assert run_cli(["sweep", "--quiet"]).code == 0
    source.write_bytes(whole)
    assert ask(line(source)).out == ""
    result = run_cli(["holds", FLAG], stdin=line(source) + "\n")
    assert (result.code, result.out) == (0, line(source) + "\n")
    assert "1 of 1 held, 1 held but for session-owner lines" in result.err


def test_the_flag_still_says_no_to_a_damaged_copy(ccw_env: dict[str, str], root: Path) -> None:
    source = swept(ccw_env)
    copy = archived(root, f"{UUID_A}.jsonl")
    data = copy.read_bytes()
    copy.write_bytes(owner() + data[:50] + b"\0" * 20 + data[70:])
    assert run_cli(["holds", FLAG], stdin=line(source) + "\n").out == ""


A, B = b'{"type":"user","n":1}\n', b'{"type":"assistant","n":2}\n'


@pytest.mark.parametrize(
    ("source", "kept", "answer"),
    [
        (A + B, owner() + A + owner() + B + owner(), True),
        (A + owner() + B, A + owner() + owner(via=None) + B, True),
        (A + B, A + B, True),
        (A + B, B + owner() + A, False),
        (A + B, A + owner(), False),
        (A, A + owner() + B, False),
        (A + owner(), A, False),
        (A + B, A + owner(extra="x") + B, False),
        (A + B, A + owner(via=3) + B, False),
        (A + B, A + owner(accountUuid=None) + B, False),
        (A + B, A + owner(type="user") + B, False),
        (A + B, A + b'{"type":"session-owner"\n' + B, False),
        (A + B, A + owner()[:-2] + b', "via": "again"}\n' + B, False),
        (A + B, A + b"\n" + B, False),
        (A + B, A + owner() + B[:-1], False),
    ],
)
def test_only_whole_known_owner_lines_may_be_missing(
    source: bytes, kept: bytes, answer: bool
) -> None:
    assert owner_lines.lacks_only_owner_lines(source, kept) is answer
