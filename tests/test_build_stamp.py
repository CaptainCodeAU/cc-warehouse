"""Oracle tests: a frozen build that is not its tag's release cannot pass as one.

WHY (#8550). On 28 Nov 2026 two machines both reported `ccw` 0.1.4: one ran the
PyPI release, the other a frozen build of master 188 commits later, with an
archive marker and an `--init` the release did not have. One version string
named two very different programs, so "runs 0.1.4" proved nothing. The same
thing happened again with 0.1.5 the next day.

THE MECHANISM. A build hook (`hatch_build.py`, build-time only; the runtime
stays stdlib) writes `cc_warehouse/_build.json` into every wheel and sdist: the
commit, whether the tree had uncommitted changes, and how many commits HEAD is
past the tag `v<version>`. At run time `buildinfo` reads it and:

- `ccw doctor`'s install line names it ("build: v0.1.6 release", or "NOT the
  v0.1.6 release: 12 commits past it, from abc1234");
- `ccw --version` keeps its FIRST line exactly the plain version, because other
  machines' scripts take their version from line 1 (dotfiles' install.sh and
  Network_Plan's sweep scripts, answers recorded in the job plan of 2 Dec), and
  adds a SECOND line only when the build is not the release.

A missing stamp is "unknown", never "release": an absent file must not read as
the safe answer (the 2026-08-03 direct_url.json lesson in test_doctor_install_mode).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tarfile
import zipfile
from pathlib import Path

import pytest

from cc_warehouse import buildinfo

REPO_ROOT = Path(__file__).resolve().parent.parent

RELEASE = buildinfo.BuildInfo(
    version="0.1.6", commit="a" * 40, dirty=False, tag="v0.1.6", commits_past_tag=0
)
PAST = buildinfo.BuildInfo(
    version="0.1.6", commit="abc1234" + "0" * 33, dirty=False, tag="v0.1.6", commits_past_tag=12
)


# ---------------------------------------------------------------------------
# What a person reads
# ---------------------------------------------------------------------------


def test_a_clean_build_at_its_tag_is_the_release() -> None:
    assert buildinfo.is_release(RELEASE)
    assert buildinfo.summary(RELEASE) == "v0.1.6 release"
    assert buildinfo.version_lines(RELEASE, "0.1.6") == ["0.1.6"]


def test_a_build_past_its_tag_says_so_and_names_the_commit() -> None:
    assert not buildinfo.is_release(PAST)
    text = buildinfo.summary(PAST)
    assert text.startswith("NOT the v0.1.6 release"), text
    assert "12 commits past it" in text
    assert "abc1234" in text


def test_uncommitted_changes_are_never_the_release() -> None:
    dirty = buildinfo.BuildInfo(
        version="0.1.6", commit="a" * 40, dirty=True, tag="v0.1.6", commits_past_tag=0
    )
    assert not buildinfo.is_release(dirty)
    assert "uncommitted changes" in buildinfo.summary(dirty)


def test_a_tag_missing_from_history_is_never_the_release() -> None:
    lost = buildinfo.BuildInfo(
        version="0.1.6", commit="a" * 40, dirty=False, tag="v0.1.6", commits_past_tag=None
    )
    assert not buildinfo.is_release(lost)
    assert "v0.1.6 is not in its history" in buildinfo.summary(lost)


def test_a_stamp_for_another_version_is_never_the_release() -> None:
    """A stale `_build.json` from an earlier build beside a newer package."""
    assert not buildinfo.is_release(RELEASE, running_version="0.1.7")
    assert "0.1.6" in buildinfo.summary(RELEASE, running_version="0.1.7")


def test_no_stamp_is_unknown_never_release() -> None:
    assert not buildinfo.is_release(None)
    assert buildinfo.summary(None).startswith("unknown")
    # --version still prints the plain version, and only that: an editable
    # checkout or a pre-stamp build is not a claim either way.
    assert buildinfo.version_lines(None, "0.1.6") == ["0.1.6"]


def test_version_line_one_stays_the_plain_version_for_other_machines() -> None:
    """Line 1 is what dotfiles' install.sh and Network_Plan's sweep scripts parse
    (first X.Y.Z, and a plain-X.Y.Z check for the archive config). A suffix
    there would switch off a box's archive config; so the warning is line 2."""
    lines = buildinfo.version_lines(PAST, "0.1.6")
    assert lines[0] == "0.1.6"
    assert len(lines) == 2
    assert lines[1].startswith("build: NOT the v0.1.6 release"), lines[1]


# ---------------------------------------------------------------------------
# Reading the stamp
# ---------------------------------------------------------------------------


def test_read_round_trips_a_written_stamp(tmp_path: Path) -> None:
    path = tmp_path / "_build.json"
    path.write_text(json.dumps(buildinfo.to_json(PAST)), encoding="utf-8")
    assert buildinfo.read(path) == PAST


@pytest.mark.parametrize("content", ["", "not json", "[]", '{"version": 1}'])
def test_an_unreadable_stamp_is_unknown(tmp_path: Path, content: str) -> None:
    path = tmp_path / "_build.json"
    path.write_text(content, encoding="utf-8")
    assert buildinfo.read(path) is None


def test_a_missing_stamp_is_unknown(tmp_path: Path) -> None:
    assert buildinfo.read(tmp_path / "_build.json") is None


# ---------------------------------------------------------------------------
# Computing the stamp from git (what the build hook calls)
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    done = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, env=env
    )
    return done.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    (root / "f.txt").write_text("one\n", encoding="utf-8")
    _git(root, "add", "f.txt")
    _git(root, "commit", "-q", "-m", "one")
    return root


def test_from_git_at_the_tag_is_zero_past(repo: Path) -> None:
    _git(repo, "tag", "v1.0.0")
    info = buildinfo.from_git(repo, "1.0.0", environ={})
    assert info is not None
    assert info.commit == _git(repo, "rev-parse", "HEAD")
    assert info.commits_past_tag == 0
    assert info.dirty is False
    assert buildinfo.is_release(info)


def test_from_git_counts_commits_past_the_tag(repo: Path) -> None:
    _git(repo, "tag", "v1.0.0")
    for n in range(2):
        (repo / "f.txt").write_text(f"{n}\n", encoding="utf-8")
        _git(repo, "commit", "-q", "-am", f"c{n}")
    info = buildinfo.from_git(repo, "1.0.0", environ={})
    assert info is not None and info.commits_past_tag == 2
    assert not buildinfo.is_release(info)


def test_from_git_sees_uncommitted_tracked_changes(repo: Path) -> None:
    _git(repo, "tag", "v1.0.0")
    (repo / "f.txt").write_text("changed\n", encoding="utf-8")
    info = buildinfo.from_git(repo, "1.0.0", environ={})
    assert info is not None and info.dirty is True


def test_from_git_without_the_tag_is_none_past(repo: Path) -> None:
    info = buildinfo.from_git(repo, "1.0.0", environ={})
    assert info is not None and info.commits_past_tag is None


def test_the_ci_tag_ref_counts_when_the_checkout_has_no_tag(repo: Path) -> None:
    """The release workflow checks out the pushed tag shallowly; GITHUB_REF and
    GITHUB_SHA name it even when the tag ref itself was not fetched."""
    head = _git(repo, "rev-parse", "HEAD")
    env = {"GITHUB_REF": "refs/tags/v1.0.0", "GITHUB_SHA": head}
    info = buildinfo.from_git(repo, "1.0.0", environ=env)
    assert info is not None and info.commits_past_tag == 0
    # ...but only for the commit it names, and only for this version's tag.
    wrong_version = buildinfo.from_git(repo, "1.0.1", environ=env)
    assert wrong_version is not None and wrong_version.commits_past_tag is None
    other = {"GITHUB_REF": "refs/tags/v1.0.0", "GITHUB_SHA": "f" * 40}
    wrong_commit = buildinfo.from_git(repo, "1.0.0", environ=other)
    assert wrong_commit is not None and wrong_commit.commits_past_tag is None


def test_from_git_outside_a_repo_is_none(tmp_path: Path) -> None:
    assert buildinfo.from_git(tmp_path, "1.0.0", environ={}) is None


# ---------------------------------------------------------------------------
# The real artifacts carry the stamp
# ---------------------------------------------------------------------------


_BUILD_INPUTS = ("pyproject.toml", "README.md", "LICENSE", "hatch_build.py")


def _build_copy(dest: Path) -> None:
    """What a build needs, copied from the working tree (uncommitted edits
    included, so the build under test is the code under test) into a scratch
    repo of its own. Not `git ls-files`: the 3090's copy of the repo has no
    .git (test-runner-3090 #5778), and this test must run there too."""
    for name in _BUILD_INPUTS:
        shutil.copy2(REPO_ROOT / name, dest / name)
    shutil.copytree(
        REPO_ROOT / "src",
        dest / "src",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "_build.json"),
    )


def _stamp_in_wheel(wheel: Path) -> dict[str, object]:
    with zipfile.ZipFile(wheel) as zf:
        return json.loads(zf.read("cc_warehouse/_build.json"))


def _stamp_in_sdist(sdist: Path) -> dict[str, object]:
    with tarfile.open(sdist, "r:gz") as tf:
        for member in tf.getmembers():
            if member.name.endswith("/src/cc_warehouse/_build.json"):
                handle = tf.extractfile(member)
                assert handle is not None
                return json.loads(handle.read())
    raise AssertionError(f"no src/cc_warehouse/_build.json in {sdist}")


def test_built_artifacts_carry_the_stamp_at_and_past_the_tag(tmp_path: Path) -> None:
    """`uv build` makes the sdist from git, then the wheel FROM THAT SDIST,
    where there is no .git: the stamp must survive that hop. Then one commit
    past the tag, the new build must say so."""
    if shutil.which("uv") is None or shutil.which("git") is None:
        pytest.skip("uv and git are needed to build a real artifact")
    work = tmp_path / "src"
    work.mkdir()
    _build_copy(work)
    _git(work, "init", "-q")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "snapshot")
    import tomllib

    version = tomllib.loads((work / "pyproject.toml").read_text(encoding="utf-8"))["project"][
        "version"
    ]
    _git(work, "tag", f"v{version}")

    def build(out: Path) -> tuple[dict[str, object], dict[str, object]]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GITHUB_")}
        subprocess.run(
            ["uv", "build", "--out-dir", str(out)],
            cwd=work, capture_output=True, text=True, check=True, env=env,
        )
        (wheel,) = out.glob("*.whl")
        (sdist,) = out.glob("*.tar.gz")
        return _stamp_in_wheel(wheel), _stamp_in_sdist(sdist)

    wheel, sdist = build(tmp_path / "at-tag")
    head = _git(work, "rev-parse", "HEAD")
    for stamp in (wheel, sdist):
        assert stamp["commit"] == head
        assert stamp["commits_past_tag"] == 0
        assert stamp["dirty"] is False

    (work / "README.md").write_text("one more commit\n", encoding="utf-8")
    _git(work, "commit", "-q", "-am", "past the tag")
    wheel, sdist = build(tmp_path / "past-tag")
    for stamp in (wheel, sdist):
        assert stamp["commits_past_tag"] == 1
    assert not (work / "src" / "cc_warehouse" / "_build.json").exists(), (
        "the build hook must not leave a stamp in the source tree, where an"
        " editable run would read a stale one"
    )
