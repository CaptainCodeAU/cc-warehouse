"""An archive root that goes away during a build by hand or an import (#1694), and a
build by hand that the next sweep does not repeat (#8565)."""

from pathlib import Path

import pytest
from test_sweep_root_pause import (
    UUID_A,
    UUID_B,
    UUID_C,
    FakeTime,
    Share,
    capture_then,
    cataloged,
    configure,
    install,
    seed,
)

from cc_warehouse import archive
from cc_warehouse import build as build_module
from conftest import run_cli, warehouse_root


@pytest.fixture
def share(ccw_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Share:
    install(monkeypatch, FakeTime())
    return Share(configure(ccw_env, tmp_path))


def test_an_import_stops_with_one_line_when_the_root_never_returns(
    ccw_env: dict[str, str], share: Share, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(ccw_env, UUID_A, UUID_B, UUID_C)
    capture_then(monkeypatch, UUID_A, share.drop)
    source = str(Path(ccw_env["HOME"]) / ".claude" / "projects")
    result = run_cli(["import", "--from", source])
    assert result.code != 0
    lines = [line for line in result.err.splitlines() if line.strip()]
    assert len(lines) == 1 and lines[0].startswith("import stopped:"), result.err
    assert "2 item(s) not looked at" in lines[0]
    assert cataloged(ccw_env) == {UUID_A}
    assert not share.root.exists()
    assert archive.archive_owed(warehouse_root(ccw_env))


def _drop_at_first_mirror(monkeypatch: pytest.MonkeyPatch, share: Share) -> None:
    real = build_module._mirror  # pyright: ignore[reportPrivateUsage]
    fired: list[bool] = []

    def wrapped(*args: object, **kwargs: object) -> object:
        if not fired:
            fired.append(True)
            share.drop()
            raise OSError(5, "Input/output error")
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(build_module, "_mirror", wrapped)


def test_a_build_by_hand_stops_with_one_line(
    ccw_env: dict[str, str], share: Share, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(ccw_env, UUID_A, UUID_B, UUID_C)
    assert run_cli(["sweep"]).code == 0
    _drop_at_first_mirror(monkeypatch, share)
    built = (warehouse_root(ccw_env) / archive.BUILT_FILE).read_bytes()
    result = run_cli(["build", "--rebuild"])
    assert result.code != 0
    lines = [line for line in result.err.splitlines() if line.strip()]
    assert len(lines) == 1 and lines[0].startswith("build stopped:"), result.err
    assert not share.root.exists()
    assert (warehouse_root(ccw_env) / archive.BUILT_FILE).read_bytes() == built


def test_the_sweep_after_a_build_by_hand_does_not_build_again(
    ccw_env: dict[str, str], share: Share, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(ccw_env, UUID_A)
    assert run_cli(["sweep"]).code == 0
    (warehouse_root(ccw_env) / archive.BUILT_FILE).unlink()  # a build is owed
    assert run_cli(["build"]).code == 0
    assert not archive.archive_owed(warehouse_root(ccw_env))
