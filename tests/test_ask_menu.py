"""Oracle tests: the server's fixed menu (#11540, stage 3). A question is JSON on standard
input; whatever the menu does not name is refused, and nothing is ever guessed."""

import json
import sqlite3
from collections.abc import Callable, Sequence
from typing import cast

import pytest

from cc_warehouse import answer, menu

GOOD: dict[str, object] = {
    "ask": menu.FORM,
    "word": "search",
    "words": ["zebra"],
    "options": {"limit": "5", "all": True},
    "zone": "Australia/Melbourne",
}


def raw(**changes: object) -> bytes:
    return json.dumps({**GOOD, **changes}).encode()


def refused(data: bytes) -> str:
    with pytest.raises(menu.Refused) as caught:
        menu.read(data)
    return caught.value.said


def test_a_question_comes_back_as_it_was_asked() -> None:
    asked = menu.Question("search", ("a b", "c"), {"fts": True, "project": "x y"}, "UTC")
    assert menu.read(menu.write(asked)) == asked


def test_the_menu_is_these_words_and_no_other() -> None:
    assert set(menu.MENU) == {"status", "health", "search", "find"}


@pytest.mark.parametrize(
    "word", ["sweep", "answer", "share", "render", "archive", "", "Status", "status ", "../status",
             "status; id", None, 5, ["status"], {"status": 1}]
)
def test_any_other_word_is_refused(word: object) -> None:
    refused(raw(word=word, words=[], options={}))


@pytest.mark.parametrize(
    "options",
    [
        {"update": True},
        {"rebuild": True},
        {"config": "/etc/passwd"},
        {"no-config": True},
        {"out": "/tmp/x"},
        {"help": True},
        {"--all": True},
        {"all": "yes"},
        {"all": False},
        {"all": 1},
        {"limit": True},
        {"limit": 5},
        {"limit": None},
        {"machine": ["a"]},
        # As a value it would reach the verb's own reading of its words.
        {"project": "--update"},
        {"machine": "-x"},
        [],
        ["all"],
        "all",
        None,
    ],
)
def test_an_option_off_the_menu_is_refused(options: object) -> None:
    refused(raw(options=options))


@pytest.mark.parametrize(
    "words", ["zebra", None, [5], [None], [["a"]], ["--update"], ["-h"], ["ok", "--rebuild"],
              ["\ud800"], ["nul\0"], {"a": 1}]
)
def test_words_that_are_not_words_are_refused(words: object) -> None:
    refused(raw(words=words))


@pytest.mark.parametrize("word", ["status", "health"])
def test_a_question_with_nothing_to_add_takes_nothing(word: str) -> None:
    menu.read(raw(word=word, words=[], options={}))
    refused(raw(word=word, words=["x"], options={}))
    refused(raw(word=word, words=[], options={"all": True}))


@pytest.mark.parametrize(
    "zone", ["Mars/Base", "../../etc/passwd", "/etc/localtime", "", "UTC\n", "AEST-10", None, 5,
             "x" * 5000]
)
def test_a_zone_that_is_not_one_is_refused(zone: object) -> None:
    refused(raw(zone=zone))


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\n",
        b"search zebra",
        b"[]",
        b"null",
        b"\xff\xfe",
        b"[" * 60_000,
        raw()[:-1],
        raw() + raw(),
        raw(more="x"),
        json.dumps({k: v for k, v in GOOD.items() if k != "zone"}).encode(),
    ],
)
def test_what_is_not_one_whole_question_is_refused(data: bytes) -> None:
    refused(data)


def test_a_question_that_is_too_long_is_refused() -> None:
    assert "too long" in refused(raw(words=["x" * menu.QUESTION_LIMIT]))


def test_another_form_of_question_names_both() -> None:
    said = refused(raw(ask=menu.FORM + 1))
    assert "version" in said


@pytest.mark.parametrize("form", [True, "1", 1.0, None])
def test_a_form_is_a_whole_number(form: object) -> None:
    refused(raw(ask=form))


def test_a_refusal_never_repeats_what_was_asked() -> None:
    """A refusal ends up in a log. The question holds words nobody else should read."""
    secret = "sk-private-words"
    for change in (
        {"word": secret}, {"options": {secret: True}}, {"options": {"limit": f"-{secret}"}},
        {"words": [f"-{secret}"]}, {"zone": secret}, {secret: 1},
    ):
        assert secret not in refused(raw(**change))


@pytest.mark.parametrize("limit", ["201", "99999999999999999999", "000201"])
def test_more_results_than_the_most_are_refused(limit: str) -> None:
    assert "200" in refused(raw(options={"limit": limit}))
    menu.read(raw(options={"limit": "200"}))


def find(words: list[str], options: dict[str, object]) -> bytes:
    return raw(word="find", words=words, options=options)


def test_find_takes_keys_or_days() -> None:
    menu.read(find(["s:0123456789ab", "0123456789ab"], {}))
    menu.read(find([], {"since": "2026-01-05", "until": "2026-01-06"}))
    for data in (
        find([], {}),
        find(["s:0123456789ab"], {"since": "2026-01-05"}),
        find(["../../etc"], {}),
        find(["s:"], {}),
        find(["s:0123\n"], {}),
        find(["zebra"], {}),
        find([], {"project": "x"}),
    ):
        refused(data)
    assert "500" in refused(find(["s:0123456789ab"] * 501, {}))


# --- the server's one entry ------------------------------------------------------------


def serve(
    data: bytes, runner: Callable[[Sequence[str]], int | answer.Ran]
) -> tuple[int, dict[str, object]]:
    def run(args: Sequence[str]) -> answer.Ran:
        ran = runner(args)
        return answer.Ran(ran) if isinstance(ran, int) else ran

    kind, reply = answer.serve({"search": run, "status": run, "health": run}, data)
    assert reply.endswith(b"\n") and reply.count(b"\n") == 1
    assert len(reply) <= menu.ANSWER_LIMIT
    return kind, json.loads(reply)


def test_a_verb_gets_only_what_the_menu_let_through() -> None:
    got: list[list[str]] = []

    def runner(args: Sequence[str]) -> int:
        got.append(list(args))
        print("found $(id) `id` ; é")
        return 1

    kind, reply = serve(raw(words=["$(id)", "; rm x", "a\nb"]), runner)
    assert kind == menu.ANSWERED
    assert got == [["--all", "--limit", "5", "$(id)", "; rm x", "a\nb"]]
    assert (reply["exit"], reply["out"], reply["err"]) == (1, "found $(id) `id` ; é\n", "")
    assert reply["refused"] is None


def test_a_refused_question_runs_nothing() -> None:
    def runner(args: Sequence[str]) -> int:
        raise AssertionError("ran")

    kind, reply = serve(raw(options={"update": True}), runner)
    assert kind == menu.REFUSED
    assert isinstance(reply["refused"], str)
    assert (reply["exit"], reply["out"], reply["err"]) == (None, "", "")


def test_a_verb_that_breaks_says_so_without_the_question(
    capfd: pytest.CaptureFixture[str],
) -> None:
    def runner(args: Sequence[str]) -> int:
        print("half an answer")
        raise OSError(f"no such file: {args[-1]}")

    kind, reply = serve(raw(words=["private-word"]), runner)
    assert kind == menu.CRASH
    assert "OSError" in str(reply["refused"])
    assert "private-word" not in json.dumps(reply)
    assert reply["out"] == ""
    assert capfd.readouterr() == ("", "")


def test_text_over_the_limit_is_refused_whole() -> None:
    def runner(args: Sequence[str]) -> int:
        print("x" * menu.ANSWER_LIMIT)
        return 0

    kind, reply = serve(raw(), runner)
    assert (kind, reply["out"]) == (menu.REFUSED, "")
    assert "ask for less" in str(reply["refused"])


def test_rows_that_do_not_fit_are_left_out_from_the_end_and_counted() -> None:
    """Counted as it travels: one of these letters takes 6 bytes."""
    rows: list[object] = [[float(n), "m", "\u65e5" * 300, "s"] for n in range(2000)]

    def runner(args: Sequence[str]) -> answer.Ran:
        return answer.Ran(0, {"rows": rows, "total": 2000})

    _kind, reply = serve(raw(), runner)
    data = cast("dict[str, object]", reply["data"])
    kept = cast("list[object]", data["rows"])
    assert 700 < len(kept) < 900
    assert kept == rows[: len(kept)]
    assert data["left_out"] == 2000 - len(kept)


@pytest.mark.parametrize(
    ("raised", "kind", "says"),
    [
        (sqlite3.OperationalError("database is locked"), menu.BUSY, "busy"),
        (sqlite3.OperationalError("no such table: private"), menu.CRASH, "failed"),
        (MemoryError("private"), menu.MEMORY, "memory"),
    ],
)
def test_each_way_to_fail_has_its_own_end(raised: Exception, kind: int, says: str) -> None:
    def runner(args: Sequence[str]) -> int:
        raise raised

    ended, reply = serve(raw(), runner)
    assert ended == kind
    assert says in str(reply["refused"])
    assert "private" not in str(reply)
