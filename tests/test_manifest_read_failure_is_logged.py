"""A drive that fails while a build asks "is this folder current" is written down (#1700)."""

from pathlib import Path

import pytest

from cc_warehouse import archive, render, store


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    for name in archive.GENERATED_NAMES:
        (tmp_path / name).write_text("{}")
    store.take_write_faults()
    return tmp_path


def _asked(folder: Path) -> bool:
    return archive.folder_is_current(folder, "0" * 64, render.RenderOptions())


def test_a_failed_read_is_named_once(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fails(self: Path, *_args: object, **_kwargs: object) -> str:
        raise OSError(22, "Invalid argument")

    monkeypatch.setattr(Path, "read_text", fails)
    assert not _asked(folder)
    ((_at, message),) = store.take_write_faults()
    assert "manifest.json" in message
    assert "Invalid argument" in message


def test_an_ordinary_out_of_date_folder_says_nothing(folder: Path) -> None:
    assert not _asked(folder)
    (folder / "manifest.json").write_text("not json")
    assert not _asked(folder)
    (folder / "manifest.json").unlink()
    assert not _asked(folder)
    assert store.take_write_faults() == []
