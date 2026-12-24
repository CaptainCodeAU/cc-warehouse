"""Oracle tests: doctor reads the END of an uncaptured transcript, not all of
it (engage #12800, 24 Dec 2026).

Measured that day: 140 uncaptured transcripts, 1,077 MB, each parsed in full
twice per run for one timestamp; 70 s of processor time against the start
hook's 45 s limit, so the check never answered. The full parse stays the
definition of the answer: every case here compares against it.
"""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from cc_warehouse import doctor, parser, store
from cc_warehouse.config import Config

last_activity = doctor._last_activity  # pyright: ignore[reportPrivateUsage]


def line(stamp: str | None, text: str = "x", **more: object) -> bytes:
    entry: dict[str, object] = {"type": "user", "message": {"content": text}, **more}
    if stamp is not None:
        entry["timestamp"] = stamp
    return json.dumps(entry, ensure_ascii=False).encode() + b"\n"


A, B, C = (f"2026-12-24T0{n}:00:00.000Z" for n in (1, 2, 3))
BIG = "y" * 300_000

CASES: dict[str, bytes] = {
    "plain": line(A) + line(B),
    "one line": line(A),
    "no final newline": line(A) + line(B).rstrip(b"\n"),
    "torn last line": line(A) + line(B) + line(C)[:40],
    "tail without a stamp": line(A) + line(B) + line(None) * 5,
    "stamp far from the end": line(A) + line(B) + line(None, BIG) * 4,
    "one huge last line": line(A) + line(B, BIG * 5),
    "empty and wrong-typed stamps": line(A) + line("") + line(None, timestamp=7),
    "nested stamp only": line(A) + line(None, snapshot={"timestamp": C}),
    "non-object lines": line(A) + b"[1]\n3\nnull\n",
    "blank lines": b"\n\n" + line(A) + b"\n  \n",
    "crlf": line(A).replace(b"\n", b"\r\n") + line(B).replace(b"\n", b"\r\n"),
    "bare cr": line(A).replace(b"\n", b"\r") + line(B),
    "raw line separator inside a string": line(A) + line(B, "a\u2028b"),
    "bad utf-8": line(A) + b'{"timestamp": "' + B.encode() + b'", "t": "\xff\xfe"}\n',
    "bom": b"\xef\xbb\xbf" + line(A),
    "no stamps": line(None) * 3,
    "empty": b"",
    "garbage": b"not json\n",
    "loglines on one line": json.dumps({"loglines": [{"timestamp": A}]}).encode(),
    "loglines and an outer stamp": json.dumps(
        {"timestamp": C, "loglines": [{"timestamp": A}]}
    ).encode(),
    "loglines pretty-printed": json.dumps(
        {"loglines": [{"timestamp": A}, {"timestamp": B}]}, indent=1
    ).encode(),
    "loglines spread, one object a line": (
        b'{"loglines": [\n{"timestamp": "' + A.encode() + b'"},\n{"timestamp": "'
        + B.encode() + b'"}\n], "x":\n{"timestamp": "' + C.encode() + b'"}\n}\n'
    ),
}


@pytest.mark.parametrize("name", CASES)
def test_the_answer_is_the_full_parses_answer(name: str, tmp_path: Path) -> None:
    path = tmp_path / "s.jsonl"
    path.write_bytes(CASES[name])
    assert last_activity(path) == parser.parse_session(CASES[name]).last_ts


def test_a_missing_file_is_none(tmp_path: Path) -> None:
    assert last_activity(tmp_path / "gone.jsonl") is None


def test_an_ordinary_transcript_is_never_parsed_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "s.jsonl"
    path.write_bytes(line(A) + line(None, BIG) * 20 + line(B) + line(None))

    def boom(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("doctor parsed a whole transcript for one timestamp")

    monkeypatch.setattr(parser, "parse_session", boom)
    monkeypatch.setattr(Path, "read_bytes", boom)
    assert last_activity(path) == B


def _overdue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, datetime],
    cataloged: set[str], newest: datetime | None,
) -> tuple[tuple[int, str | None], list[str]]:
    source = tmp_path / "projects" / "p"
    source.mkdir(parents=True)
    known: set[str] = set()
    for name, last in files.items():
        data = line(last.isoformat(), name)
        (source / f"{name}.jsonl").write_bytes(data)
        if name in cataloged:
            known.add(store.sha256_hex(data))
    hashed: list[str] = []
    real = store.sha256_file

    def counting(path: Path, limit: int | None = None) -> str:
        hashed.append(path.stem)
        return real(path, limit)

    def in_catalog(_config: Config, hashes: set[str]) -> frozenset[str]:
        return frozenset(hashes & known)

    index = doctor._CatalogIndex(frozenset(), newest, ())  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(store, "sha256_file", counting)
    monkeypatch.setattr(doctor, "_cataloged_hashes", in_catalog)
    monkeypatch.setattr(doctor, "_catalog_index", lambda *_a: index)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    config = Config(root=tmp_path / "wh", archive_root=tmp_path / "archive")
    found = doctor._overdue(config, tmp_path / "projects")  # pyright: ignore[reportPrivateUsage]
    return found, hashed


NOW = datetime(2026, 12, 24, 3, tzinfo=UTC)


def test_only_files_that_can_change_the_verdict_are_hashed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {f"fresh{n}": NOW - timedelta(minutes=n) for n in range(5)}
    files["old"] = NOW - timedelta(days=3)
    found, hashed = _overdue(tmp_path, monkeypatch, files, set(), NOW - timedelta(hours=1))
    assert found == (1, files["old"].isoformat())
    assert sorted(hashed) == ["fresh0", "old"]


def test_a_cataloged_file_is_not_overdue_and_does_not_move_the_anchor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`ahead` is captured by hash, so it must not drag the anchor forward and
    make `waiting` look overdue; `old` is captured, so it is not overdue."""
    files = {
        "ahead": NOW + timedelta(days=5),
        "waiting": NOW,
        "old": NOW - timedelta(days=9),
    }
    found, _ = _overdue(tmp_path, monkeypatch, files, {"ahead", "old"}, None)
    assert found == (0, None)


def test_every_uncaptured_file_cataloged_is_nothing_overdue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {"a": NOW, "b": NOW - timedelta(days=9)}
    assert _overdue(tmp_path, monkeypatch, files, {"a", "b"}, None)[0] == (0, None)
