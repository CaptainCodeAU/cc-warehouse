"""A session that lost its account-owner lines and then gained a short turn is a smaller
file with a newer turn in it. "The larger copy wins" refused it, so the new turn was in
no archive until the file outgrew the old one (#11540)."""

import json
from pathlib import Path

import pytest

from cc_warehouse import archive, owner_lines, render
from conftest import basic_session

UUID = "11111111-2222-3333-4444-555555555555"
ZONE = "UTC"


def _owner(number: int) -> bytes:
    row = {
        "type": "session-owner",
        "sessionId": UUID,
        "accountUuid": f"account-{number}" * 20,
        "organizationUuid": "organisation",
    }
    return json.dumps(row).encode() + b"\n"


SAID = basic_session(session_id=UUID)
LINES = SAID.splitlines(keepends=True)
WHOLE = LINES[0] + _owner(1) + b"".join(LINES[1:]) + _owner(2) + _owner(3)
TURN = LINES[-1].replace(b"\n", b" \n")
TRIMMED = SAID
GROWN = SAID + TURN


def _source(root: Path, data: bytes) -> Path:
    return archive.write_source(root, "demo", data, ZONE, fallback_stem="x")


def _folder(root: Path, data: bytes) -> archive.FolderResult:
    options = render.RenderOptions()
    return archive.write_session_folder(root, "demo", data, options, ZONE, fallback_stem="x")


def test_the_made_up_copies_have_the_shape_this_is_about() -> None:
    assert len(GROWN) < len(WHOLE)
    assert owner_lines.grew_after_trimming(WHOLE, GROWN)
    assert not owner_lines.grew_after_trimming(WHOLE, TRIMMED)
    assert not owner_lines.grew_after_trimming(GROWN, WHOLE)


def test_the_hooks_write_takes_the_copy_with_the_newer_turn(tmp_path: Path) -> None:
    _source(tmp_path, WHOLE)
    assert _source(tmp_path, GROWN).read_bytes() == GROWN


def test_the_folder_write_takes_it_and_records_no_refusal(tmp_path: Path) -> None:
    _folder(tmp_path, WHOLE)
    result = _folder(tmp_path, GROWN)
    assert result.replaced and not result.refused_smaller
    assert result.jsonl.read_bytes() == GROWN
    assert archive.verify_folder(result.directory, ZONE) == []


@pytest.mark.parametrize(
    "offered",
    [
        TRIMMED,  # nothing new: the whole copy stays
        b"".join(LINES[1:]) + TURN,  # new, but a line of the held copy is missing
        LINES[0],
    ],
)
def test_a_copy_that_lacks_a_line_or_brings_none_is_still_refused(
    tmp_path: Path, offered: bytes
) -> None:
    _folder(tmp_path, WHOLE)
    held = next(tmp_path.glob("demo/*/*.jsonl"))
    archive.write_source(tmp_path, "demo", offered, ZONE, fallback_stem=UUID)
    assert held.read_bytes() == WHOLE
