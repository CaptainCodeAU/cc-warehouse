"""`ccw intake` and `ccw compare`: the two commands the server's jobs run (#11540)."""

import shutil
import subprocess
from pathlib import Path

import pytest
from test_compare_kinds import UUID, Pair, pair

from cc_warehouse import cli, send, store
from conftest import basic_session, entry, jsonl, run_cli

__all__ = ["pair"]
SENT = f"projects/demo/{UUID}.jsonl"


def _drop(pair: Pair, files: dict[str, bytes]) -> None:
    for rel, data in files.items():
        pair.write(pair.home, rel, data)
    send.send([send.Home(".claude", pair.home)], pair.place / "drop", pair.top / "note",
              receipt=None, full=True)


def _compare(pair: Pair, *more: str) -> tuple[int, str, str]:
    result = run_cli(["compare", "--mac", str(pair.mac), "--server", str(pair.server),
                      "--at", str(pair.place), "--state", str(pair.state), "--zone", "UTC", *more])
    return result.code, result.out, result.err


def test_intake_takes_a_batch_in_and_says_so_without_names(
    ccw_env: dict[str, str], pair: Pair
) -> None:
    _drop(pair, {SENT: basic_session(session_id=UUID)})
    first = run_cli(["intake", "--at", str(pair.place)])
    assert first.code == 0, first.err
    assert ": yes, 1 of 1 held" in first.out
    assert UUID not in first.out
    assert (pair.place / "receipt.json").is_file()
    assert run_cli(["intake", "--at", str(pair.place)]).out == "intake: nothing new\n"


def test_intake_answers_no_when_a_file_arrived_damaged(
    ccw_env: dict[str, str], pair: Pair
) -> None:
    _drop(pair, {SENT: basic_session(session_id=UUID)})
    sent = next(p for p in (pair.place / "drop").rglob("*.jsonl"))
    sent.write_bytes(b"other bytes")
    result = run_cli(["intake", "--at", str(pair.place)])
    assert result.code == 1
    assert ": no, 0 of 1 held" in result.out


def test_a_second_intake_is_a_skip(ccw_env: dict[str, str], pair: Pair) -> None:
    (pair.place / "drop").mkdir(parents=True)
    assert store.acquire_lock(pair.place, "intake")
    result = run_cli(["intake", "--at", str(pair.place)])
    store.release_lock(pair.place, "intake")
    assert result.code == 0
    assert "skipped" in result.out


def test_wrong_calls_are_refused_and_write_nothing(
    ccw_env: dict[str, str], tmp_path: Path
) -> None:
    assert run_cli(["intake"]).code == 2
    assert run_cli(["intake", "--at", str(tmp_path / "no")]).code == 2
    assert run_cli(["compare", "--mac", "x"]).code == 2
    assert not (tmp_path / "no").exists()


def test_a_clean_night_exits_0_and_its_phone_line_holds_no_name(
    ccw_env: dict[str, str], pair: Pair
) -> None:
    pair.ready()
    code, out, err = _compare(pair)
    assert code == 0, out + err
    line, phone = out.splitlines()
    assert "clean yes, 1 in a row" in line
    assert phone.startswith("phone: ")


def test_a_night_with_a_difference_exits_1_and_only_the_line_names_it(
    ccw_env: dict[str, str], pair: Pair
) -> None:
    pair.ready()
    extra = "aaaaaaaa-1111-4222-8333-444444444444"
    pair.only_server(basic_session(session_id=extra), extra)
    code, out, _err = _compare(pair)
    line, phone = out.splitlines()
    assert code == 1
    assert extra in line
    assert extra not in phone and "1 unexplained" in phone


def test_an_archive_compared_with_itself_is_refused(
    ccw_env: dict[str, str], pair: Pair
) -> None:
    result = run_cli(["compare", "--mac", str(pair.mac), "--server", str(pair.mac),
                      "--at", str(pair.place), "--state", str(pair.state), "--zone", "UTC"])
    assert result.code == 2
    assert not pair.state.exists()


def test_a_packed_file_is_read_through_zstd(tmp_path: Path) -> None:
    if shutil.which("zstd") is None:
        pytest.skip("no zstd here")
    plain = tmp_path / "-odd name.jsonl"
    plain.write_bytes(jsonl(entry("user", "hello", "2026-01-05T10:00:00.000Z")))
    subprocess.run(["zstd", "-q", "--", str(plain)], check=True)
    assert cli._unzstd(Path(f"{plain}.zst")) == plain.read_bytes()  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(subprocess.CalledProcessError):
        cli._unzstd(plain)  # pyright: ignore[reportPrivateUsage]
