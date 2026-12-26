"""A session is told from a sub-agent by its first message, not by its whole file."""

import json

import pytest

from cc_warehouse import archive
from conftest import basic_session, entry, jsonl

STAMP = "2026-01-05T10:00:00.000Z"


def test_a_long_session_is_known_after_its_first_message(monkeypatch: pytest.MonkeyPatch) -> None:
    data = basic_session() + jsonl(*(entry("user", str(n), STAMP) for n in range(2000)))
    decoded: list[object] = []
    real = json.loads

    def loads(text: str) -> object:
        decoded.append(text)
        return real(text)

    monkeypatch.setattr(json, "loads", loads)
    assert archive.agent_id_of(data) is None
    assert len(decoded) < 20


def test_one_late_message_without_the_id_still_makes_it_a_session() -> None:
    own = {**entry("user", "x", STAMP), "agentId": "a1"}
    assert archive.agent_id_of(jsonl(*[own] * 50)) == "a1"
    assert archive.agent_id_of(jsonl(*[own] * 50, entry("user", "y", STAMP))) is None
