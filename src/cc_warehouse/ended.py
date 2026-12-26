"""Sessions that ended without their SessionEnd hook (`ccw sweep --ended`, #12822).

Closing a tab or a pane ends Claude Code before it runs a hook, so such a session's only
copy waits in `~/.claude/projects` for the nightly sweep. On 2026-12-26 that was 112
sessions by the evening. This finds them cheaply, by size and age and never by reading
them all, so a timer can run it through the day.

It reads the source tree and the catalog only. Saving goes through the hook's own routine.
"""

import re
import sqlite3
import time
from collections.abc import Sequence
from pathlib import Path

from cc_warehouse.config import Config

# Untouched this long counts as ended. An open session saved early is harmless: its own
# end, or the next run, saves the longer copy over it (DESIGN section 15, replace-if-larger).
IDLE_SECONDS = 30 * 60
# Older than this is the nightly sweep's. It also ends the retries of one that keeps failing.
RECENT_SECONDS = 3 * 24 * 3600

_SESSION_FILE = re.compile(r"([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.jsonl")


def _largest_saved(root: Path) -> dict[str, int]:
    """session uuid -> the size of its largest saved copy; read-only."""
    path = root / "catalog.sqlite"
    if not path.is_file():
        return {}
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        rows: list[tuple[str, int]] = conn.execute(
            "SELECT session_uuid, MAX(size_bytes) FROM session"
            " WHERE session_uuid IS NOT NULL GROUP BY session_uuid"
        ).fetchall()
    finally:
        conn.close()
    return dict(rows)


def waiting(config: Config, sources: Sequence[Path], now: float | None = None) -> list[Path]:
    """Every session file that is idle, recent, and longer than any saved copy of it,
    newest first. Only `<source>/<project>/<uuid>.jsonl`: sub-agents travel with theirs."""
    at = time.time() if now is None else now
    saved = _largest_saved(config.root)
    found: list[tuple[float, Path]] = []
    for source in sources:
        for path in source.glob("*/*.jsonl"):
            name = _SESSION_FILE.fullmatch(path.name)
            if name is None:
                continue
            try:
                info = path.stat()
            except OSError:
                continue  # packed or moved since the listing: the nightly sweep names it
            idle = at - info.st_mtime
            # R1: ordering only, to choose what to look at; the capture decides by content.
            if IDLE_SECONDS <= idle <= RECENT_SECONDS and info.st_size > saved.get(name[1], 0):
                found.append((info.st_mtime, path))
    return [path for _when, path in sorted(found, reverse=True)]
