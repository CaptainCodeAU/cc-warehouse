"""What a machine may ask the server, and how it is written down (#11540, stage 3).

The one home of the menu and its limits, read by both sides: `ask.py` on the machine,
`answer.py` on the server. A question is one JSON object on standard input, so none of
its words is ever on a command line. What is not named here is refused, never passed over.
"""

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# The form of question and answer. A change that an older ccw could misread adds one.
FORM = 1
QUESTION_LIMIT = 64 * 1024
# Of the whole answer as it travels, where one letter can take 6 bytes.
ANSWER_LIMIT = 1_500_000
# The most results one search may ask for, and the most sessions one `find` may name.
MOST_RESULTS = 200
MOST_SESSIONS = 500
# How long the server works on one question before it gives up.
SECONDS = 120.0


@dataclass(frozen=True)
class Item:
    """One word of the menu: whether it takes words, and which options."""

    words: bool = False
    flags: frozenset[str] = frozenset()
    values: frozenset[str] = frozenset()


MENU: dict[str, Item] = {
    "status": Item(),
    # What `ccw doctor` says on the server, of the server.
    "health": Item(),
    "search": Item(
        words=True,
        flags=frozenset({"messages", "all", "fts"}),
        values=frozenset({"machine", "project", "since", "until", "limit"}),
    ),
    # Which sessions these are and where they lie: by key, or by day. Nothing they say.
    "find": Item(words=True, values=frozenset({"since", "until"})),
}


# How `ccw answer` ends, for whoever runs it: the kind and never the words.
ANSWERED, REFUSED, BUSY, LATE, MEMORY, CRASH = 0, 2, 3, 4, 5, 6


class Refused(Exception):
    """No answer. `said` never repeats the question: it may end up in a log."""

    def __init__(self, said: str, kind: int = REFUSED) -> None:
        super().__init__(said)
        self.said = said
        self.kind = kind


@dataclass(frozen=True)
class Question:
    word: str
    words: tuple[str, ...]
    # An option with no value is there as True, and is left out otherwise.
    options: Mapping[str, str | bool]
    # The asker's time zone: a day and a time mean the asker's.
    zone: str

    def args(self) -> list[str]:
        """The same question as the verb's own arguments."""
        found: list[str] = []
        for name, value in sorted(self.options.items()):
            found.append(f"--{name}")
            if isinstance(value, str):
                found.append(value)
        return [*found, *self.words]


def write(question: Question) -> bytes:
    row = {
        "ask": FORM,
        "word": question.word,
        "words": list(question.words),
        "options": dict(question.options),
        "zone": question.zone,
    }
    return json.dumps(row).encode()


def one_row(data: bytes) -> dict[str, object] | None:
    """The one JSON object in `data`, or None."""
    try:
        row: object = json.loads(data)
    except (ValueError, RecursionError):
        return None
    return cast("dict[str, object]", row) if isinstance(row, dict) else None


def is_zone(name: str) -> bool:
    if not re.fullmatch(r"[A-Za-z0-9_+-]+(/[A-Za-z0-9_+-]+)*", name) or len(name) > 100:
        return False
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return False
    return True


def _text(value: object, what: str) -> str:
    """A word or a value. One that starts with a dash would be read as an option by the
    verb, so `--project --update` could start a write."""
    if not isinstance(value, str):
        raise Refused(f"{what} is not text")
    if value.startswith("-"):
        raise Refused(f"{what} starts with a dash; leave the dash out")
    if "\0" in value or any("\ud800" <= one <= "\udfff" for one in value):
        raise Refused(f"{what} holds a character that cannot be sent")
    return value


def read(data: bytes) -> Question:
    """The question in `data`, every part of it checked against the menu."""
    if len(data) > QUESTION_LIMIT:
        raise Refused("the question is too long; ask with fewer words")
    row = one_row(data)
    if row is None:
        raise Refused("that is not a whole question")
    form = row.get("ask")
    if type(form) is not int:
        raise Refused("that is not a question")
    if form != FORM:
        raise Refused(
            f"the question has form {form} and this version of ccw reads form {FORM};"
            " put the same ccw on both machines"
        )
    if set(row) != {"ask", "word", "words", "options", "zone"}:
        raise Refused("the question has a part missing, or one this ccw does not know")
    word, words, options, zone = row["word"], row["words"], row["options"], row["zone"]
    item = MENU.get(word) if isinstance(word, str) else None
    if item is None or not isinstance(word, str):
        raise Refused(f"that is not on the menu, which is: {', '.join(MENU)}")
    if not isinstance(words, list) or not isinstance(options, dict):
        raise Refused("the words or the options are not in the right form")
    if words and not item.words:
        raise Refused(f"{word} takes no words")
    checked = tuple(_text(one, "a word") for one in cast("list[object]", words))
    kept: dict[str, str | bool] = {}
    for name, value in cast("dict[str, object]", options).items():
        if name in item.flags and value is True:
            kept[name] = True
        elif name in item.values:
            kept[name] = _text(value, f"the value of --{name}")
        else:
            raise Refused(f"{word} was given an option the server does not take")
    if not isinstance(zone, str) or not is_zone(zone):
        raise Refused("the time zone is not one this machine knows")
    _check_amount(word, checked, kept)
    return Question(word, checked, kept, zone)


_KEY = re.compile(r"(s:)?[0-9a-f]{1,64}")


def _check_amount(word: str, words: tuple[str, ...], options: Mapping[str, str | bool]) -> None:
    limit = str(options.get("limit", ""))
    if limit.isdecimal() and (len(limit) > 9 or int(limit) > MOST_RESULTS):
        raise Refused(f"--limit is at most {MOST_RESULTS} when the server is asked")
    if word != "find":
        return
    if bool(words) == bool(options):
        raise Refused("find takes session keys, or days, and not both")
    if len(words) > MOST_SESSIONS:
        raise Refused(f"that is over {MOST_SESSIONS} sessions; ask for fewer at a time")
    if not all(_KEY.fullmatch(one) for one in words):
        raise Refused("that is not a session key, which looks like s:0123456789ab")
