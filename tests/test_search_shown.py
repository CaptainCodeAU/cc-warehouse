"""Oracle tests: what a search shows of each hit, and what that costs (#11540, stage 3)."""

import contextlib
import sqlite3
from collections.abc import Generator
from pathlib import Path

import pytest

from cc_warehouse import search, share

GITHUB = "ghp_" + "a1B2" * 10
AWS = "AKIA" + "ABCD1234" * 2
KEY = (
    "-----BEGIN RSA " "PRIVATE KEY-----\n"
    "MIIab/cd+ef\nZZ/short/lines\n"
    "-----END RSA " "PRIVATE KEY-----"
)


def _index(*talks: tuple[str, list[str]]) -> sqlite3.Connection:
    conn = search._connect(Path(":memory:"))  # pyright: ignore[reportPrivateUsage]
    mid = 0
    for sid, (title, texts) in enumerate(talks, start=1):
        conn.execute(
            "INSERT INTO session VALUES (?,'m',?,'widget','u','2026-01-05',NULL,?,?,0,1,1)",
            (sid, f"f{sid}", f"key{sid}", title),
        )
        for text in texts:
            mid += 1
            conn.execute("INSERT INTO message VALUES (?,?)", (mid, sid))
            conn.execute(
                "INSERT INTO msg (rowid, text, role, ts) VALUES (?,?,'user','')", (mid, text)
            )
    return conn


@pytest.fixture()
def many() -> Generator[sqlite3.Connection]:
    talks = [(f"t{n}", ["a zebra here", "two zebra zebra"]) for n in range(30)]
    with contextlib.closing(_index(*talks)) as conn:
        yield conn


def test_showing_more_results_does_not_search_again(many: sqlite3.Connection) -> None:
    """Each result shown once ran the whole search again: 200 took 31 s on a real index."""

    def searches(limit: int) -> int:
        seen: list[str] = []
        many.set_trace_callback(seen.append)
        hits, total = search.find_sessions(many, search.Query(("zebra",), limit=limit))
        many.set_trace_callback(None)
        assert (len(hits), total) == (limit, 30)
        return sum(" MATCH " in one for one in seen)

    assert searches(25) == searches(1)


def test_a_session_shows_its_best_message(many: sqlite3.Connection) -> None:
    hits, _total = search.find_sessions(many, search.Query(("zebra",), limit=30))
    assert {one.snippet for one in hits} == {"two [zebra] [zebra]"}


@pytest.mark.parametrize("secret", [GITHUB, AWS, KEY, "sk-ant-" + "x9_-" * 8])
@pytest.mark.parametrize("place", ["zebra {}", "{} zebra", "zebra one two {} three"])
def test_a_masked_search_never_shows_a_secret(secret: str, place: str) -> None:
    text = place.format(secret)
    with contextlib.closing(_index((text, [text]))) as conn:
        query = search.Query(("zebra",), mask=True)
        (session,), _ = search.find_sessions(conn, query)
        (message,), _ = search.find_messages(conn, query)
    for shown in (session.snippet, message.snippet, session.title or ""):
        assert "[REDACTED]" in shown
        assert not any(part in shown for part in secret.split() if len(part) > 7)
    assert "[zebra]" in session.snippet


def test_a_secret_cut_by_the_snippets_edge_is_still_hidden() -> None:
    """The pieces of a key with dashes are words of their own, so a snippet can end inside
    it, where what is left no longer looks like a key."""
    secret = "sk-ant-" + "-".join(f"part{n}" for n in range(12))
    text = "zebra " + "word " * 9 + secret
    with contextlib.closing(_index(("t", [text]))) as conn:
        plain = search.find_messages(conn, search.Query(("zebra",)))[0][0].snippet
        masked = search.find_messages(conn, search.Query(("zebra",), mask=True))[0][0].snippet
    assert "part0" in plain and "part11" not in plain
    assert "part0" not in masked


def test_a_search_for_the_secret_itself_does_not_show_it() -> None:
    with contextlib.closing(_index(("t", [f"the key is {AWS} ok"]))) as conn:
        (hit,), total = search.find_sessions(conn, search.Query((AWS,), mask=True))
    assert total == 1
    assert AWS not in hit.snippet


def test_without_a_secret_masking_changes_nothing() -> None:
    texts = ["a zebra at /home/alice/x, commit " + "0a" * 20, "x " * 50 + "zebra" + " y" * 50]
    with contextlib.closing(_index(("zebra title", texts))) as conn:
        for find in (search.find_sessions, search.find_messages):
            plain = find(conn, search.Query(("zebra",)))
            assert find(conn, search.Query(("zebra",), mask=True)) == plain


def test_a_title_cut_inside_a_secret_loses_the_piece() -> None:
    assert share.mask_secrets("see ghp_a1B2a1B2a1B2...") == "see [REDACTED]..."
    assert share.mask_secrets("a short end...") == "a short end..."
