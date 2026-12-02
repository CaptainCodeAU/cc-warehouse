"""Build hook: stamp every wheel and sdist with the commit it came from (#8550).

Build-time only; nothing at run time imports this file or hatchling. It writes
`cc_warehouse/_build.json` (see `src/cc_warehouse/buildinfo.py`) INTO THE
ARTIFACT through `force_include`, never into the source tree, where an editable
run would later read a stale stamp.

`uv build` makes the sdist from the git checkout, then the wheel from that sdist,
where there is no `.git`. So: with git, compute the stamp; without git, carry
the stamp the sdist already holds; with neither, write nothing (run time then
reports "unknown", never "release"). An editable install gets no stamp.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from hatchling.builders.hooks.plugin.interface import BuildHookInterface

_IN_SDIST = "src/cc_warehouse/_build.json"
_IN_WHEEL = "cc_warehouse/_build.json"


def _buildinfo(root: Path) -> Any:
    """Load buildinfo.py by path: importing the package would need it installed."""
    spec = importlib.util.spec_from_file_location(
        "_ccw_buildinfo", root / "src" / "cc_warehouse" / "buildinfo.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclasses looks its module up in sys.modules while the class is made.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class CustomBuildHook(BuildHookInterface):  # type: ignore[type-arg]
    _written: str | None = None

    def initialize(self, version: str, build_data: dict[str, Any]) -> None:
        if version == "editable":
            return
        root = Path(self.root)
        target = _IN_WHEEL if self.target_name == "wheel" else _IN_SDIST
        mod = _buildinfo(root)
        info = mod.from_git(root, self.metadata.version, environ=os.environ)
        if info is not None:
            fd, name = tempfile.mkstemp(prefix="ccw-build-", suffix=".json")
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(mod.to_json(info), handle, indent=2, sort_keys=True)
                handle.write("\n")
            self._written = name
            build_data["force_include"][name] = target
            return
        carried = root / _IN_SDIST
        if carried.is_file():
            build_data["force_include"][str(carried)] = target

    def finalize(self, version: str, build_data: dict[str, Any], artifact_path: str) -> None:
        # Our own temp file, made above; nothing else is ever removed here.
        if self._written is not None:
            Path(self._written).unlink(missing_ok=True)
            self._written = None
