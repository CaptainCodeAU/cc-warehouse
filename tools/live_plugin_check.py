"""Is the cc-capture plugin Claude Code runs the one in this repo? (#13307)

Read-only. Exit 0 when every file is the same, 1 when the live copy is behind or
cannot be found. A push or a ccw reinstall never updates the plugin: the steps that do
are in docs/operations.md, "Picking up a change to the plugin's hooks".
"""

import json
import sys
from pathlib import Path

KEY = "cc-capture@cc-warehouse"
PLUGIN = "plugins/cc-capture"


def main(home: Path) -> int:
    repo = Path(__file__).resolve().parent.parent
    try:
        registry = json.loads((home / ".claude/plugins/installed_plugins.json").read_text())
        live = Path(registry["plugins"][KEY][0]["installPath"])
    except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
        print(f"live plugin: not found ({type(exc).__name__}: {exc})")
        return 1
    source = repo / PLUGIN
    listed = [
        path.relative_to(source).as_posix()
        for path in sorted(source.rglob("*"))
        if path.is_file() and "__pycache__" not in path.parts and path.name != ".DS_Store"
    ]
    behind = []
    for name in listed:
        copy = live / name
        if not copy.is_file() or copy.read_bytes() != (source / name).read_bytes():
            behind.append(name)
    if behind or not listed:
        print(f"live plugin: BEHIND the repo ({live.name}): {', '.join(behind) or 'no files'}")
        return 1
    print(f"live plugin: same as the repo ({live.name})")
    return 0


if __name__ == "__main__":
    sys.exit(main(Path.home()))
