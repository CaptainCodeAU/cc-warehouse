"""Oracle tests: a sweep does not read back a sub-agent it already filed (#8759).

The skip must cost nothing that the nightly read gave: a changed, missing, damaged,
refused or orphaned sub-agent is still met, and every copy is still read in full at
least once in 7 days.
"""

from pathlib import Path

import pytest

from cc_warehouse import filed, store
from cc_warehouse import sweep as sweep_module
from cc_warehouse.config import Config, load_config
from conftest import (
    basic_session,
    claude_projects,
    mark_archive,
    record_opens,
    subagent_meta,
    subagent_session,
    warehouse_root,
    write_transcript,
)

UUID = "a3111111-1111-4111-8111-111111111111"
ITEM = "agent-sub1.jsonl"


class Rig:
    def __init__(self, env: dict[str, str], root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.env, self.root, self.day = env, root, 800_000
        cfg = Path(env["HOME"]) / ".config" / "cc-warehouse"
        cfg.mkdir(parents=True, exist_ok=True)
        (cfg / "config.toml").write_text(
            f'root = "{warehouse_root(env)}"\narchive_timezone = "Australia/Melbourne"\n'
            f'archive_root = "{root}"\n',
            encoding="utf-8",
        )
        env["XDG_CONFIG_HOME"] = str(cfg.parent)
        mark_archive(root, "Australia/Melbourne")
        monkeypatch.setattr(filed, "today", lambda: self.day)
        self.config: Config = load_config(xdg_config_home=cfg.parent, env=env)
        self.parent = claude_projects(env) / "-tmp-proj" / UUID
        self.source = self.parent / "subagents" / ITEM

    def plant(self, data: bytes | None = None) -> None:
        self.source.parent.mkdir(parents=True, exist_ok=True)
        self.source.write_bytes(data or subagent_session(agent_id="sub1", parent_uuid=UUID))
        self.source.with_name("agent-sub1.meta.json").write_bytes(subagent_meta())

    def session(self) -> None:
        path = write_transcript(self.env, basic_session(session_id=UUID), session_id=UUID)
        self.source = path.parent / UUID / "subagents" / ITEM

    def sweep(self) -> str:
        return {o.item: o.action for o in sweep_module.sweep(self.config).outcomes}[ITEM]

    def copy(self) -> Path:
        found = [p for p in self.root.rglob("*sub1*.jsonl") if "subagents" in str(p)]
        assert len(found) == 1, found
        return found[0]

    def note(self) -> Path:
        return warehouse_root(self.env) / filed.FILED_FILE


@pytest.fixture
def rig(ccw_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Rig:
    made = Rig(ccw_env, tmp_path / "archive", monkeypatch)
    made.session()
    made.plant()
    sweep_module.sweep(made.config)
    return made


def test_a_filed_subagent_is_not_read_back(rig: Rig) -> None:
    copy = str(rig.copy())
    with record_opens(rig.root) as opened:
        assert rig.sweep() == "skipped_unchanged"
    assert copy not in opened


def test_without_the_note_it_is_read_back(rig: Rig) -> None:
    """The control for the test above: the instrument sees the read."""
    rig.note().unlink()
    copy = str(rig.copy())
    with record_opens(rig.root) as opened:
        assert rig.sweep() == "skipped_unchanged"
    assert copy in opened


@pytest.mark.parametrize("text", ["", "[]", "{}", '{"archive_root": "/elsewhere", "filed": {}}'])
def test_a_note_that_cannot_be_used_means_the_full_read(rig: Rig, text: str) -> None:
    rig.note().write_text(text, encoding="utf-8")
    copy = str(rig.copy())
    with record_opens(rig.root) as opened:
        assert rig.sweep() == "skipped_unchanged"
    assert copy in opened


def test_every_copy_is_read_within_seven_days_and_the_reads_spread_out() -> None:
    keys = [store.sha256_hex(str(n).encode()) for n in range(700)]
    read_on = dict.fromkeys(keys, 800_000)
    per_night: list[int] = []
    for day in range(800_001, 800_029):
        tonight = [k for k in keys if filed.due(k, read_on[k], day)]
        per_night.append(len(tonight))
        read_on.update(dict.fromkeys(tonight, day))
        assert all(day - at < filed.EVERY_DAYS for at in read_on.values())
    assert max(per_night) < 200, "no night may read them all"


def test_a_missed_week_and_a_clock_set_back_both_read() -> None:
    key = store.sha256_hex(b"x")
    assert filed.due(key, 800_000, 800_009)
    assert filed.due(key, 800_000, 799_000)
    assert not filed.due(key, 800_000, 800_000)


def test_damage_that_keeps_the_size_is_healed_within_the_week(rig: Rig) -> None:
    copy = rig.copy()
    whole = copy.read_bytes()
    copy.write_bytes(b"\0" * len(whole))
    for _ in range(filed.EVERY_DAYS):
        rig.day += 1
        rig.sweep()
    assert copy.read_bytes() == whole


def test_a_missing_or_shorter_copy_is_filed_again_at_once(rig: Rig) -> None:
    copy = rig.copy()
    whole = copy.read_bytes()
    copy.write_bytes(whole[:-5])
    assert rig.sweep() == "archived-subagent"
    copy.unlink()
    assert rig.sweep() == "archived-subagent"
    assert copy.read_bytes() == whole


def test_a_grown_subagent_and_a_changed_meta_are_filed(rig: Rig) -> None:
    grown = subagent_session(agent_id="sub1", parent_uuid=UUID, prompt="A much longer ask " * 20)
    rig.plant(grown)
    assert rig.sweep() == "archived-subagent"
    assert rig.copy().read_bytes() == grown
    meta = rig.source.with_name("agent-sub1.meta.json")
    meta.write_bytes(b'{"agentType": "changed"}')
    assert rig.sweep() == "archived-subagent"
    assert (rig.copy().parent / "meta.json").read_bytes() == b'{"agentType": "changed"}'


def test_the_version_a_longer_one_replaced_is_refused_in_the_open(rig: Rig) -> None:
    short = rig.source.read_bytes()
    rig.plant(subagent_session(agent_id="sub1", parent_uuid=UUID, prompt="Much longer " * 30))
    assert rig.sweep() == "archived-subagent"
    rig.plant(short)
    assert rig.sweep() == "refused-subagent"


def test_a_refused_subagent_is_reported_every_time(rig: Rig) -> None:
    rig.plant(rig.source.read_bytes().replace(b"REUSE", b"REUSA"))
    assert [rig.sweep(), rig.sweep()] == ["refused-subagent"] * 2


def test_an_orphan_is_offered_again_until_its_session_arrives(
    ccw_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(ccw_env, tmp_path / "archive", monkeypatch)
    rig.plant()
    assert rig.sweep() == "archived-subagent-orphaned"
    assert not rig.note().exists(), "an orphan is never noted as filed"
    rig.session()
    rig.plant()
    sweep_module.sweep(rig.config)
    nested = [p for p in rig.root.rglob("*sub1*.jsonl") if f"_{UUID}/subagents/" in str(p)]
    assert len(nested) == 1


def test_a_note_that_cannot_be_saved_fails_nothing(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.note().unlink()

    def refuse(_self: filed.FiledSubagents) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(filed.FiledSubagents, "save", refuse)
    assert rig.sweep() == "skipped_unchanged"
    assert "not recorded: disk full" in capsys.readouterr().err
