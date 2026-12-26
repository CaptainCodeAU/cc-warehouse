"""A session whose pages were never drawn is mended by the nightly sweep, however old (#1677).

The save's background step can die before it draws anything. `ccw doctor` and `ccw repair`
look at the newest 25 folders only, so such a folder went quiet once 25 newer ones existed.
"""

from pathlib import Path

import pytest
from test_doctor_quick_desync import basic_session, configure

from cc_warehouse import archive
from conftest import entry, jsonl, run_ccw, write_transcript

LOST = "dddddddd-4444-4444-8444-dddddddddddd"


@pytest.mark.parametrize("left", ("only the transcript", "no manifest", "one page gone"))
def test_the_nightly_sweep_draws_what_a_dead_save_left_undrawn(
    ccw_env: dict[str, str], tmp_path: Path, left: str
) -> None:
    root = tmp_path / "archive"
    configure(ccw_env, root)
    write_transcript(ccw_env, basic_session(session_id=LOST), session_id=LOST)
    assert run_ccw(["sweep", "--quiet"], ccw_env).code == 0
    folder = next(f for f in archive.walk_folders(root) if LOST in f.name)
    pages = [folder / name for name in ("transcript.md", "conversation.html", "manifest.json")]
    assert all(page.is_file() for page in pages)
    gone = {"only the transcript": pages, "no manifest": pages[2:], "one page gone": pages[:1]}
    for page in gone[left]:
        page.unlink()
    for day in range(30):
        newer = f"f{day:07d}-6666-4666-8666-ffffffffffff"
        stamp = f"2027-03-{day + 1:02d}T10:00:00.000Z"
        write_transcript(
            ccw_env,
            jsonl(
                entry("user", f"newer {day}", stamp, session_id=newer),
                entry("assistant", "ok, working on it now", stamp, session_id=newer),
            ),
            session_id=newer,
        )

    assert run_ccw(["sweep", "--quiet"], ccw_env).code == 0

    assert all(page.is_file() for page in pages)
