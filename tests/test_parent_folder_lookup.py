"""Oracle tests: finding a session's folder asks the drive about that folder only (#8759).

On a network share each `is_dir` is a round trip. The lookup runs once per sub-agent
per sweep, so its cost must not grow with the number of sessions in the project.
"""

from pathlib import Path

import pytest

from cc_warehouse import archive

UUID = "a3111111-1111-4111-8111-111111111111"


def test_the_lookup_asks_the_drive_only_about_the_matching_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "proj"
    for n in range(20):
        (project / f"2026-01-01-0000_b3222222-2222-4222-8222-{n:012d}").mkdir(parents=True)
    wanted = project / f"2026-01-02-0000_{UUID}"
    wanted.mkdir()
    asked: list[Path] = []
    real = Path.is_dir

    def counting(self: Path, *args: object, **kwargs: object) -> bool:
        asked.append(self)
        return real(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "is_dir", counting)
    assert archive.session_folder(tmp_path, "proj", UUID, "UTC") == wanted
    assert [p for p in asked if p.parent == project] == [wanted]


def test_a_file_with_the_matching_name_is_not_a_session_folder(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    (project / f"2026-01-02-0000_{UUID}").write_text("not a folder", encoding="utf-8")
    assert archive.session_folder(tmp_path, "proj", UUID, "UTC") is None
