"""tools/live_plugin_check.py says when the plugin Claude Code runs is behind (#13307)."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
PLUGIN = REPO / "plugins" / "cc-capture"


def _run(home: Path) -> tuple[int, str]:
    done = subprocess.run(
        [sys.executable, str(REPO / "tools" / "live_plugin_check.py")],
        env={**os.environ, "HOME": str(home)}, capture_output=True, text=True,
    )
    return done.returncode, done.stdout + done.stderr


@pytest.mark.skipif(not (REPO / ".git").exists(), reason="needs the git checkout")
def test_same_then_behind_then_absent(tmp_path: Path) -> None:
    live = tmp_path / "live"
    shutil.copytree(PLUGIN, live)
    registry = tmp_path / ".claude" / "plugins" / "installed_plugins.json"
    assert _run(tmp_path)[0] == 1
    registry.parent.mkdir(parents=True)
    registry.write_text(
        json.dumps({"plugins": {"cc-capture@cc-warehouse": [{"installPath": str(live)}]}})
    )
    assert _run(tmp_path) == (0, "live plugin: same as the repo (live)\n")
    (live / "hooks" / "ccw-hook.py").write_text("old")
    code, said = _run(tmp_path)
    assert code == 1
    assert "BEHIND" in said and "ccw-hook.py" in said and "hooks.json" not in said
