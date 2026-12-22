"""Oracle tests: the parser and the full verify hold one line, not one file (#12213).

`ccw archive --verify` was killed at 3.37 GB on a 4 GB machine: the parser held a
payload's bytes, its text, every line and every decoded entry at once, and the
verify read each recorded file whole. Two properties, and the first outranks the
second:

1. EVERY ANSWER IS THE SAME as 0.1.13's (`reference_parser.py`, frozen), field by
   field, however the payload is cut into blocks.
2. The peak follows the longest LINE, not the file size. The one exception is
   stated and tested: a payload whose first line is not JSON on its own may be one
   JSON document (`loglines`), which json cannot read in pieces.
"""

import json
import random
import tracemalloc
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
import reference_parser

from cc_warehouse import archive, parallel, parser, store
from cc_warehouse.render import RenderOptions
from conftest import DEFAULT_UUID, basic_session, entry, jsonl, run_cli

TS = "2026-01-05T10:00:00.000Z"
USER = json.dumps(entry("user", "Real prompt", TS))
REPLY = json.dumps(entry("assistant", "Reply", "2026-01-05T10:00:05.000Z"))
BOM = b"\xef\xbb\xbf"

# Every boundary str.splitlines() knows. A split on b"\n" gives other answers.
BREAKS = ("\n", "\r", "\r\n", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029")


def _loglines(*items: object, **extra: object) -> bytes:
    return json.dumps({"loglines": list(items), **extra}).encode()


def _cases() -> dict[str, bytes]:
    user, reply = entry("user", "Real prompt", TS), entry("assistant", "Reply", TS)
    raw_u2028 = json.dumps(
        {"loglines": [entry("user", "a\u2028b", TS)]}, ensure_ascii=False
    ).encode()
    cases: dict[str, bytes] = {
        "empty": b"",
        "blank": b" \n\n\t \r\n",
        "basic": basic_session(),
        "no-final-newline": f"{USER}\n{REPLY}".encode(),
        "blank-first": f"\n \n{USER}\n{REPLY}\n".encode(),
        "bom": BOM + basic_session(),
        "bom-only": BOM,
        "half-bom": BOM[:2],
        "one-byte-bom": BOM[:1],
        "two-boms": BOM * 2 + basic_session(),
        "bad-utf8": b'{"type":"user","cwd":"\xff\xfe\xe2\x82","message":{"content":"x"}}\n' * 2,
        "cut-utf8-at-end": basic_session() + "\u20ac".encode()[:2],
        "cut-astral-at-end": basic_session() + "\U0001f600".encode()[:3],
        "raw-surrogate-bytes": b'{"type":"user","message":{"content":"\xed\xa0\x80"}}\n',
        "lone-surrogates": b'{"type":"user","cwd":"\\ud83d","message":{"content":"hi \\udc00"}}\n',
        "surrogate-key": b'{"\\ud83d":1,"type":"user","message":{"content":"x"}}\n',
        "astral": jsonl(entry("user", "smile \U0001f600 done", TS)),
        "not-json-first": b"this is not json {\n" + basic_session(),
        "broken-object-first": b'{"type": "user", \n' + basic_session(),
        "non-objects": b'1\n"x"\n[1]\nnull\n' + basic_session(),
        "too-deep": b'{"a":' + b"[" * 200_000 + b"]" * 200_000 + b"}\n" + basic_session(),
        "too-deep-later": basic_session() + b'{"a":' + b"[" * 200_000 + b"\n",
        "too-deep-to-scrub": b'{"a":' + b"[" * 3_000 + b"]" * 3_000 + b"}\n" + basic_session(),
        "loglines": _loglines(user, reply),
        "loglines-bom": BOM + _loglines(user, reply),
        "loglines-indented": json.dumps({"loglines": [user, 1, reply]}, indent=2).encode(),
        "loglines-blank-around": b"\n \n" + _loglines(user) + b"\n\n",
        "loglines-odd-blank-before": b"\x0b" + _loglines(user),
        "loglines-odd-blank-after": _loglines(user) + b"\x0c\n",
        "loglines-nbsp-after": _loglines(user) + "\u00a0".encode(),
        "loglines-raw-u2028": raw_u2028,
        "loglines-u2028-after": _loglines(user) + "\u2028".encode(),
        "loglines-two-boms": BOM * 2 + _loglines(user),
        "loglines-non-ascii": json.dumps(
            {"loglines": [entry("user", "\u20ac \U0001f600", TS)]}, ensure_ascii=False
        ).encode(),
        "loglines-not-a-list": b'{"loglines": 3}',
        "loglines-empty": b'{"loglines": []}',
        "loglines-deep-item": b'{"loglines":[{"a":' + b"[" * 3_000 + b"]" * 3_000 + b"}]}",
        "loglines-then-jsonl": _loglines(user, sessionId="s-1") + b"\n" + basic_session(),
        "loglines-then-garbage": _loglines(user) + b"\nnot json",
        "loglines-same-line-garbage": _loglines(user) + b" x",
        "indented-object": json.dumps(user, indent=2).encode(),
        "summary-after-user": jsonl(user, {"type": "summary", "summary": "The title"}),
        "blank-summary": jsonl({"type": "summary", "summary": "  "}, user),
        "warmup": jsonl(entry("user", "Warmup", TS), reply),
        "long-prompt": jsonl(entry("user", "word " * 100, TS)),
        "meta-first": jsonl({**user, "isMeta": True}, entry("user", "Second", TS)),
        "hidden": jsonl(entry("user", "<command>x</command>", TS), reply),
        "engaged": jsonl(entry("user", "<command>x</command>", TS), reply, reply),
        "blank-replies": jsonl(entry("user", "<c>", TS), entry("assistant", " ", TS), reply),
        "tool-calls-only": jsonl(
            entry("assistant", [{"type": "tool_use", "name": "Bash"}], TS),
            entry("assistant", [{"type": "tool_use", "name": "Bash"}], TS),
        ),
        "renamed-twice": jsonl(
            {"type": "custom-title", "customTitle": "one"},
            {"type": "ai-title", "aiTitle": "first"},
            user,
            {"type": "custom-title", "customTitle": "two"},
            {"type": "ai-title", "aiTitle": "last"},
            {"type": "ai-title", "aiTitle": ""},
        ),
        "wrong-types": jsonl(
            {"type": 1, "sessionId": 2, "cwd": None, "message": "text", "timestamp": 5},
            {"type": "assistant", "message": {"content": 7, "model": "m-1"}},
            {"type": "assistant", "message": {"content": [1, {"type": "text", "text": 9}]}},
        ),
    }
    for sep in BREAKS:
        cases[f"break-{sep!r}"] = sep.join((USER, REPLY, "", USER)).encode()
        cases[f"break-end-{sep!r}"] = (USER + sep + REPLY + sep).encode()
        cases[f"break-inside-{sep!r}"] = (
            USER + "\n" + '{"type":"summary","summary":"a' + sep + 'b"}\n' + REPLY
        ).encode()
    return cases


CASES = _cases()


def _cut(data: bytes, size: int) -> Iterator[bytes]:
    for start in range(0, len(data), size):
        yield data[start : start + size]


@pytest.mark.parametrize("name", sorted(CASES))
def test_every_answer_equals_the_frozen_parser(name: str) -> None:
    data = CASES[name]
    want = reference_parser.parse_session(data)
    assert parser.parse_session(data) == want
    assert parser.entries_of(data) == reference_parser.extract_entries(data)[0]
    if len(data) < 5_000:
        for size in (1, 2, 3, 7):
            assert parser.parse_session_blocks(_cut(data, size)) == want, size


def test_generated_payloads_equal_the_frozen_parser() -> None:
    """Fragments joined at random: the cases nobody lists. Seeded, so a red run repeats."""
    rng = random.Random(12213)
    parts = [
        *(sep.encode() for sep in BREAKS),
        USER.encode(),
        REPLY.encode(),
        _loglines(json.loads(USER)),
        b'{"type":"summary","summary":"t \\ud800"}',
        b'{"loglines":',
        b"{",
        b"}",
        b"[1]",
        b" ",
        b"\t",
        b"\n",
        b"\r",
        BOM,
        BOM[:1],
        b"\xf0\x9f\x98",
        b"\xff",
        "\u00a0\U0001f600".encode(),
    ]
    different = 0
    for _ in range(10_000):
        data = b"".join(rng.choices(parts, k=rng.randint(0, 9)))
        want = reference_parser.parse_session(data)
        assert parser.parse_session(data) == want, data
        assert parser.parse_session_blocks(_cut(data, rng.randint(1, 40))) == want, data
        different += want.line_count > 1 and want.session_uuid is not None
    assert different > 500, "control: the generator should make sessions, not only noise"


# ---------------------------------------------------------------------------
# Memory. tracemalloc counts this process's Python allocations exactly, so these
# do not depend on the machine, the allocator or what ran before.
# ---------------------------------------------------------------------------

OPTS = RenderOptions()
MIB = 1024 * 1024
# Above one block, its text, its lines and one entry; far under any file below.
CEILING = 12 * MIB


def _peak(fn: Callable[[], object]) -> int:
    tracemalloc.start()
    try:
        fn()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def _big_session(size: int, *, first: bytes = b"") -> bytes:
    line = json.dumps(entry("assistant", "z" * 4_000, TS)).encode() + b"\n"
    return first + USER.encode() + b"\n" + line * (size // len(line))


def test_parsing_does_not_hold_the_payload() -> None:
    small, large = _big_session(8 * MIB), _big_session(32 * MIB)
    peaks = [_peak(lambda data=data: parser.parse_session(data)) for data in (small, large)]
    assert max(peaks) < CEILING, peaks
    assert peaks[1] < peaks[0] * 1.5, peaks


def _verified_folder(tmp_path: Path, size: int) -> Path:
    """A real archive folder with a large session, sub-agent and tool result."""
    root = tmp_path / "archive"
    result = archive.write_session_folder(
        root, "widget", _big_session(64 * 1024), OPTS, "UTC", fallback_stem="session"
    )
    folder = result.directory
    jsonl_path = archive.sole_jsonl(folder)
    assert jsonl_path is not None
    big = _big_session(size)
    agent = folder / "subagents" / "x" / "agent-a1.jsonl"
    tool = folder / "tool-results" / "t.txt"
    for path in (jsonl_path, agent, tool):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(big)
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    sha = store.sha256_hex(big)
    manifest["source_hash"] = sha
    manifest["subagents"] = [{"agent_id": "agent-a1", "sha256": sha, "bytes": len(big)}]
    manifest["tool_results"] = [{"name": "t.txt", "sha256": sha, "bytes": len(big)}]
    (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return folder


def test_the_full_verify_does_not_hold_any_recorded_file(tmp_path: Path) -> None:
    folder = _verified_folder(tmp_path, 24 * MIB)
    peak = _peak(lambda: archive.verify_folder(folder, "UTC"))
    assert archive.verify_folder(folder, "UTC") == [], "control: the folder is sound"
    assert peak < CEILING, peak


def test_the_full_verify_still_reads_every_byte(tmp_path: Path) -> None:
    """One changed byte, same size, at the END of each large file: a check that
    stopped early, or looked only at sizes, would pass it."""
    folder = _verified_folder(tmp_path, 3 * MIB)
    names = {
        "agent-a1.jsonl": "sub-agent agent-a1 does not match its hash",
        "t.txt": "tool-result t.txt does not match its hash",
        f"{DEFAULT_UUID}.jsonl": "JSONL does not match manifest source_hash",
    }
    for name, problem in names.items():
        path = next(p for p in folder.rglob("*") if p.name == name)
        good = path.read_bytes()
        path.write_bytes(good[:-3] + b"Q" + good[-2:])
        assert [p.problem for p in archive.verify_folder(folder, "UTC")] == [problem]
        path.write_bytes(good)
    assert archive.verify_folder(folder, "UTC") == []


def test_a_grown_subagent_is_told_from_a_changed_one_without_holding_it(tmp_path: Path) -> None:
    folder = _verified_folder(tmp_path, 24 * MIB)
    agent = folder / "subagents" / "x" / "agent-a1.jsonl"
    with agent.open("ab") as handle:
        handle.write(b'{"more": 1}\n')
    peak = _peak(lambda: archive.verify_folder(folder, "UTC"))
    assert [p.grew for p in archive.verify_folder(folder, "UTC")] == [True]
    assert peak < CEILING, peak
    with agent.open("r+b") as handle:
        handle.write(b"X")
    assert [p.grew for p in archive.verify_folder(folder, "UTC")] == [False]


def test_the_budget_weighs_what_a_verify_can_hold(tmp_path: Path) -> None:
    """The session file (its longest line is at most the file) and the manifest,
    each held whole at worst, plus the read blocks. A sub-agent or a side file is
    only ever one block, so its size does not count."""
    folder = _verified_folder(tmp_path, 2 * MIB)
    session = archive.sole_jsonl(folder)
    assert session is not None
    held = session.stat().st_size + (folder / "manifest.json").stat().st_size
    weight = archive.payload_bytes(folder)
    assert held < weight <= held + 4 * MIB
    (folder / "tool-results" / "t.txt").write_bytes(b"x" * 9 * MIB)
    assert archive.payload_bytes(folder) == weight
    (folder / "manifest.json").unlink()
    assert 0 < archive.payload_bytes(folder) < weight


def test_verify_prints_progress_on_stderr_and_the_same_total(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "archive"
    for i in range(5):
        uuid = f"a{i}a{i}a{i}a{i}-0000-4000-8000-00000000000{i}"
        archive.write_session_folder(
            root, "widget", basic_session(session_id=uuid), OPTS, "UTC", fallback_stem="session"
        )
    monkeypatch.setattr(parallel, "READ_CHUNK", 1)
    monkeypatch.setattr("cc_warehouse.cli.VERIFY_PROGRESS_EVERY", 2)
    result = run_cli(["archive", "--to", str(root), "--verify"])
    assert result.code == 0, result.err
    assert result.out == "archive: 5 folders checked, 0 problems\n"
    assert result.err.splitlines() == [
        "archive: verify: 2 of 5 folders checked, 0 problems so far",
        "archive: verify: 4 of 5 folders checked, 0 problems so far",
    ]


def test_a_read_that_fails_part_way_names_the_folder_and_carries_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "archive"
    uuids = [f"a{i}a{i}a{i}a{i}-0000-4000-8000-00000000000{i}" for i in range(3)]
    for uuid in uuids:
        archive.write_session_folder(
            root, "widget", basic_session(session_id=uuid), OPTS, "UTC", fallback_stem="session"
        )
    real = store.file_blocks

    def dropping(path: Path, limit: int | None = None) -> Iterator[bytes]:
        for block in real(path, limit):
            yield block[: len(block) // 2]
            if path.stem == uuids[1]:
                raise OSError("Host is down")
            yield block[len(block) // 2 :]

    monkeypatch.setattr(store, "file_blocks", dropping)
    result = run_cli(["archive", "--to", str(root), "--verify"])
    assert result.code == 1
    assert result.out == "archive: 3 folders checked, 1 problems\n"
    assert f"{uuids[1]}: could not be verified: OSError: Host is down" in result.err
    assert len(result.err.splitlines()) == 1
