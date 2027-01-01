"""Oracle tests: the `[ask]` table (#11540, stage 3). Without it nothing asks a server;
one that cannot be used stops the verbs, because this machine's own answer may be old."""

from pathlib import Path

import pytest

from cc_warehouse.config import Config, SendTarget, load_config


def load(tmp_path: Path, text: str) -> Config:
    path = tmp_path / "config.toml"
    path.write_text(text)
    return load_config(env={"HOME": "/home/alice"}, config_path=path)


def test_asking_is_off_unless_a_server_is_named(tmp_path: Path) -> None:
    config = load(tmp_path, '[send]\nto = "box"\nkey = "/keys/one"\n')
    assert (config.ask, config.ask_problem, config.config_errors) == (None, None, ())


def test_every_key(tmp_path: Path) -> None:
    config = load(
        tmp_path,
        '[ask]\nto = "ask@box.example"\nkey = "/keys/two"\nport = 2222\n'
        'key_provider = "/usr/lib/provider.dylib"\nmachine = "this"\nview = "/Volumes/v"\n'
        '[search.roots.this]\npath = "/a"\n[search.roots.other]\npath = "/b"\n',
    )
    assert (config.ask_machine, config.ask_view) == ("this", Path("/Volumes/v"))
    assert config.ask == SendTarget(
        to="ask@box.example",
        key=Path("/keys/two"),
        port=2222,
        key_provider="/usr/lib/provider.dylib",
    )
    assert (config.ask_problem, config.send) == (None, None)


@pytest.mark.parametrize(
    "text",
    [
        'key = "/keys/one"',
        'to = "box"',
        'to = "-oProxyCommand=x"\nkey = "/k"',
        'to = "box"\nkey = "keys/not/whole"',
        'to = "box"\nkey = "/k"\nport = 0',
        'to = "box"\nkey = "/k"\nkey_provider = "a b"',
        'to = "box"\nkey = "/k"\nnot_between = "05:00-09:00"',
        'to = "box"\nkey = "/k"\nview = "not/whole"',
        'to = "box"\nkey = "/k"\nview = 5',
        'to = "box"\nkey = "/k"\nmachine = "no-such-root"',
        # Which root is the server's is never guessed.
        'to = "box"\nkey = "/k"\n[search.roots.one]\npath = "/a"',
        'to = "box"\nkey = "/k"\nmachine = "two"\n[search.roots.one]\npath = "/a"',
    ],
)
def test_a_table_that_cannot_be_used_is_named(tmp_path: Path, text: str) -> None:
    config = load(tmp_path, f"[ask]\n{text}\n")
    assert config.ask is None
    assert config.ask_problem is not None
    assert config.ask_problem.startswith("[ask]")
    assert config.ask_problem in config.config_errors


def test_an_ask_that_is_no_table_is_named(tmp_path: Path) -> None:
    assert load(tmp_path, 'ask = "box"\n').ask_problem == "[ask] is not a table"
