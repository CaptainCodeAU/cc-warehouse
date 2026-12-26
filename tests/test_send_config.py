"""Oracle tests: the `[send]` table (#11540, stage 2). Without a usable one, nothing is
ever sent, and nothing else changes."""

from datetime import time
from pathlib import Path

import pytest

from cc_warehouse.config import Config, SendTarget, load_config


def load(tmp_path: Path, text: str) -> Config:
    path = tmp_path / "config.toml"
    path.write_text(text)
    return load_config(env={"HOME": "/home/alice"}, config_path=path)


def test_sending_is_off_unless_a_server_is_named(tmp_path: Path) -> None:
    config = load(tmp_path, "")
    assert (config.send, config.send_problem, config.config_errors) == (None, None, ())


def test_every_key(tmp_path: Path) -> None:
    config = load(
        tmp_path,
        '[send]\nto = "drop@box.example"\nkey = "/keys/one"\nport = 2222\n'
        'key_provider = "/usr/lib/provider.dylib"\nnot_between = "05:00-09:30"\n',
    )
    assert config.send == SendTarget(
        to="drop@box.example",
        key=Path("/keys/one"),
        port=2222,
        key_provider="/usr/lib/provider.dylib",
        not_between=(time(5), time(9, 30)),
    )
    assert config.send_problem is None


def test_only_the_server_and_the_key_are_needed(tmp_path: Path) -> None:
    config = load(tmp_path, '[send]\nto = "box"\nkey = "/keys/one"\n')
    assert config.send == SendTarget(to="box", key=Path("/keys/one"))


@pytest.mark.parametrize(
    "text",
    [
        'key = "/keys/one"',  # a table with no server is a mistake, not "off"
        'to = "box"',
        'to = "-oProxyCommand=x"\nkey = "/k"',
        'to = "box; id"\nkey = "/k"',
        'to = "box:22"\nkey = "/k"',
        "to = 5\nkey = '/k'",
        'to = "box"\nkey = "/keys/with a space"',
        'to = "box"\nkey = "keys/not/whole"',
        'to = "box"\nkey = "/k"\nport = "22"',
        'to = "box"\nkey = "/k"\nport = 0',
        'to = "box"\nkey = "/k"\nport = true',
        'to = "box"\nkey = "/k"\nkey_provider = "a b"',
        'to = "box"\nkey = "/k"\nkey_provider = 5',
        'to = "box"\nkey = "/k"\nnot_between = "5 to 9"',
        'to = "box"\nkey = "/k"\nnot_between = "05:00-25:00"',
        'to = "box"\nkey = "/k"\nnot_between = "05:00-05:00"',
        'to = "box"\nkey = "/k"\nkeys = "a typo"',
    ],
)
def test_a_table_that_cannot_be_used_is_named_and_sends_nothing(
    tmp_path: Path, text: str
) -> None:
    config = load(tmp_path, f"[send]\n{text}\n")
    assert config.send is None
    assert config.send_problem is not None
    assert config.send_problem.startswith("[send]")
    assert config.send_problem in config.config_errors


def test_a_send_that_is_no_table_is_named(tmp_path: Path) -> None:
    config = load(tmp_path, 'send = "box"\n')
    assert config.send is None
    assert config.send_problem == "[send] is not a table"


@pytest.mark.parametrize(
    ("window", "at", "inside"),
    [
        ("05:00-09:00", time(4, 59), False),
        ("05:00-09:00", time(5), True),
        ("05:00-09:00", time(8, 59), True),
        ("05:00-09:00", time(9), False),
        ("22:00-06:00", time(23), True),
        ("22:00-06:00", time(5, 59), True),
        ("22:00-06:00", time(12), False),
    ],
)
def test_the_quiet_time_may_cross_midnight(
    tmp_path: Path, window: str, at: time, inside: bool
) -> None:
    config = load(tmp_path, f'[send]\nto = "box"\nkey = "/k"\nnot_between = "{window}"\n')
    assert config.send is not None
    assert config.send.quiet_at(at) is inside


def test_a_quiet_time_with_a_time_zone_is_refused(tmp_path: Path) -> None:
    """It could not be compared with this machine's own time."""
    text = '[send]\nto = "a@b"\nkey = "/k"\nnot_between = "05:00Z-09:00Z"\n'
    config = load(tmp_path, text)
    assert config.send is None
    assert "not_between" in (config.send_problem or "")
