"""Which commit a built `ccw` came from, and whether it is its tag's release (#8550).

On 28 Nov 2026 two machines both reported 0.1.4: the PyPI release, and a frozen
build of master 188 commits later. One version string named two programs. The
build hook (`hatch_build.py`, build-time only) calls `from_git` and writes the
result as `cc_warehouse/_build.json` into every wheel and sdist; at run time
`read` loads it and `ccw doctor` / `ccw --version` say what it means.

A MISSING OR UNREADABLE STAMP IS "UNKNOWN", NEVER "RELEASE". An absent file must
not read as the safe answer: that is the direct_url.json lesson of 2026-08-03
(see `doctor.install_mode`).

Stdlib only. `from_git` runs git through `subprocess` and is used only at build
time; nothing at run time runs git.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast

STAMP_NAME = "_build.json"


@dataclass(frozen=True)
class BuildInfo:
    """`commits_past_tag` is None when the tag is not in the commit's history."""

    version: str
    commit: str
    dirty: bool
    tag: str
    commits_past_tag: int | None


def stamp_path() -> Path:
    """Where the stamp sits beside the package that is actually running."""
    return Path(__file__).with_name(STAMP_NAME)


def to_json(info: BuildInfo) -> dict[str, object]:
    return {
        "version": info.version,
        "commit": info.commit,
        "dirty": info.dirty,
        "tag": info.tag,
        "commits_past_tag": info.commits_past_tag,
    }


def read(path: Path | None = None) -> BuildInfo | None:
    """The stamp at `path` (default: beside this module), or None if absent or bad."""
    target = stamp_path() if path is None else path
    try:
        raw = cast(object, json.loads(target.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    data = cast(dict[str, object], raw)
    version, commit, dirty, tag = (data.get(k) for k in ("version", "commit", "dirty", "tag"))
    past = data.get("commits_past_tag")
    if not (
        isinstance(version, str)
        and isinstance(commit, str)
        and isinstance(dirty, bool)
        and isinstance(tag, str)
        and (past is None or (isinstance(past, int) and not isinstance(past, bool)))
    ):
        return None
    return BuildInfo(version, commit, dirty, tag, past)


def is_release(info: BuildInfo | None, running_version: str | None = None) -> bool:
    """True only for a clean build exactly at `v<version>`, of the running version."""
    if info is None or info.dirty or info.commits_past_tag != 0:
        return False
    return running_version is None or running_version == info.version


def summary(info: BuildInfo | None, running_version: str | None = None) -> str:
    """One phrase for a person: "v0.1.6 release" or "NOT the v0.1.6 release: ..."."""
    if info is None:
        return "unknown (no build stamp)"
    if running_version is not None and running_version != info.version:
        return (
            f"unknown (the build stamp is for {info.version},"
            f" but this is {running_version})"
        )
    if is_release(info):
        return f"{info.tag} release"
    why: list[str] = []
    if info.commits_past_tag is None:
        why.append(f"{info.tag} is not in its history")
    elif info.commits_past_tag > 0:
        n = info.commits_past_tag
        why.append(f"{n} commit{'s' if n != 1 else ''} past it")
    if info.dirty:
        why.append("uncommitted changes")
    why.append(f"from {info.commit[:7]}")
    return f"NOT the {info.tag} release: " + ", ".join(why)


def version_lines(info: BuildInfo | None, running_version: str) -> list[str]:
    """What `ccw --version` prints. LINE 1 IS ALWAYS THE PLAIN VERSION: other
    machines' scripts take their version from it (dotfiles' install.sh needs a
    plain X.Y.Z there for the archive config; Network_Plan's sweeps take the first
    run of digits). A build that is not the release adds line 2."""
    lines = [running_version]
    if info is not None and not is_release(info, running_version):
        lines.append("build: " + summary(info, running_version))
    return lines


def _git(repo: Path, *args: str) -> str | None:
    try:
        done = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def from_git(repo: Path, version: str, *, environ: Mapping[str, str]) -> BuildInfo | None:
    """Build-time: read the stamp from the git checkout at `repo`, or None if it
    is not one. `environ` supplies GITHUB_REF / GITHUB_SHA: a release workflow's
    shallow tag checkout names its tag there even when the tag ref is absent."""
    if _git(repo, "rev-parse", "--is-inside-work-tree") != "true":
        return None
    commit = _git(repo, "rev-parse", "HEAD")
    if not commit:
        return None
    status = _git(repo, "status", "--porcelain", "--untracked-files=no")
    dirty = status is None or status != ""
    tag = f"v{version}"
    past: int | None = None
    if _git(repo, "rev-parse", "-q", "--verify", f"refs/tags/{tag}^{{commit}}"):
        is_ancestor = subprocess.run(
            ["git", "-C", str(repo), "merge-base", "--is-ancestor", tag, "HEAD"],
            capture_output=True,
            check=False,
        )
        if is_ancestor.returncode == 0:
            count = _git(repo, "rev-list", "--count", f"{tag}..HEAD")
            past = int(count) if count is not None and count.isdigit() else None
    if past is None and (
        environ.get("GITHUB_REF") == f"refs/tags/{tag}" and environ.get("GITHUB_SHA") == commit
    ):
        past = 0
    return BuildInfo(version, commit, dirty, tag, past)
