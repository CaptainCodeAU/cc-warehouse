"""Sessions of the server's archive, for the verbs that read one whole (#11540, stage 3).

The server says which sessions they are and where they lie (`find`), and nothing of what
they hold. Their bytes come from a read-only view of its archive, mounted on this machine,
and count only when they hash to what the server named.
"""

import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import cast

from cc_warehouse import archive, ask, build, catalog, menu, share, store
from cc_warehouse.config import Config

_FIELDS = ("hash", "short", "label", "first_ts", "slug", "session_uuid", "folder")
NOT_THE_COPY = "the file in the view is not the copy the server named; try again in a minute"


# --- on the server ---------------------------------------------------------------------


def rows(
    config: Config, keys: Sequence[str], keep: Callable[[str | None], bool]
) -> dict[str, object]:
    """The sessions `keys` name, or every one `keep` takes when there are none. From the
    catalogue alone: no session folder is looked at, so none needs to be in sight."""
    found: list[build.Head] = []
    absent: list[list[str | None]] = []
    with closing(catalog.open_catalog(config.root)) as conn:
        if not keys:
            found = build.heads_for_window(conn, keep, config)
        for key in keys:
            short = key.removeprefix("s:")
            head = build.head_for_short(conn, short, config)
            if head is not None:
                found.append(head)
                continue
            there = conn.execute("SELECT 1 FROM session WHERE short = ?", (short,)).fetchone()
            absent.append([key, build.why_not_head(conn, short, config) if there else None])
    if len(found) > menu.MOST_SESSIONS:
        raise menu.Refused(f"that is {len(found)} sessions, over {menu.MOST_SESSIONS};"
                           " ask for fewer days")
    return {
        "rows": [
            [head.hash, head.short, head.label, head.first_ts, head.slug, head.session_uuid,
             _folder(config, head)]
            for head in found
        ],
        "absent": absent,
    }


def _folder(config: Config, head: build.Head) -> str:
    top = Path("/")
    folder = build.archive_dir(
        top,
        head.label,
        head.first_ts,
        head.session_uuid,
        config.archive_timezone,
        fallback_stem=build.session_stem(head.session_uuid, head.short),
    )
    return folder.relative_to(top).as_posix()


# --- on this machine -------------------------------------------------------------------


@dataclass(frozen=True)
class Places:
    """`absent` is each key with no session to read, and why when it has one at all."""

    sessions: tuple[share.Resolved, ...]
    folders: Mapping[str, str]
    absent: tuple[tuple[str, str | None], ...]
    view: Path

    def read(self, item: share.Resolved) -> bytes:
        """The session's own bytes, or an OSError."""
        stem = build.session_stem(item.session_uuid, item.short)
        data = (self.view / self.folders[item.short] / f"{stem}.jsonl").read_bytes()
        if store.sha256_hex(data) != item.hash:
            raise OSError(NOT_THE_COPY)
        return data


def _is_inside(folder: str, stem: str) -> bool:
    parts = PurePosixPath(folder).parts
    return (
        len(parts) == 2
        and not any(one in ("/", "..") for one in parts)
        and "\0" not in folder + stem
        and "/" not in stem
    )


def _place(raw: object) -> tuple[share.Resolved, str]:
    values = cast("list[object]", raw) if isinstance(raw, list) else []
    row = dict(zip(_FIELDS, values, strict=False))
    sha, short, label, folder = (row.get(name) for name in ("hash", "short", "label", "folder"))
    first_ts, slug, uuid = (row.get(name) for name in ("first_ts", "slug", "session_uuid"))
    if (
        len(values) != len(_FIELDS)
        or not (isinstance(sha, str) and isinstance(short, str))
        or not (isinstance(label, str) and isinstance(folder, str))
        or not (first_ts is None or isinstance(first_ts, str))
        or not (slug is None or isinstance(slug, str))
        or not (uuid is None or isinstance(uuid, str))
        or not (short and sha.startswith(short))
        or not _is_inside(folder, build.session_stem(uuid, short))
    ):
        raise ask.Failed(ask.NOT_WHOLE, "a session of another form")
    return share.Resolved(short, sha, label, slug, first_ts, uuid), folder


def view_folder(config: Config) -> Path:
    """The folder where the server's archive is mounted to read, or `ask.Failed`."""
    place = config.ask_view
    if place is None:
        raise ask.Failed("set [ask].view to the folder where the server's archive is mounted")
    try:
        there = (place / archive.ROOT_MARKER).is_file()
    except OSError:
        there = False
    if not there:
        raise ask.Failed(f"the view of the server's archive is not mounted at {place};"
                         " mount it and try again")
    return place


def find(config: Config, keys: Sequence[str], days: Mapping[str, str]) -> Places:
    """Ask the server for these sessions. Raises `ask.Failed` or `menu.Refused`."""
    view = view_folder(config)
    zone = ask.zone()
    if zone is None:
        raise menu.Refused(ask.NO_ZONE)
    asked = menu.read(menu.write(menu.Question("find", tuple(keys), dict(days), zone)))
    said = ask.ask(config, asked)
    ask.note_version(said)
    if said.code:
        raise menu.Refused(said.err.strip().removeprefix("Error: "))
    data = said.data or {}
    raw, gone = data.get("rows"), data.get("absent")
    if not isinstance(raw, list) or not isinstance(gone, list):
        raise ask.Failed(ask.NOT_WHOLE, "sessions of another form")
    if data.get("left_out"):
        raise ask.Failed("that is too many sessions for one answer; ask for fewer")
    pairs = [_place(one) for one in cast("list[object]", raw)]
    asked_for = {key.removeprefix("s:") for key in keys}
    if keys and not {item.short for item, _folder in pairs} <= asked_for:
        # Another session than the one typed must never be published or opened.
        raise ask.Failed(ask.NOT_WHOLE, "a session nobody asked for")
    absent: list[tuple[str, str | None]] = []
    for one in cast("list[object]", gone):
        match one:
            case [str() as key, (str() | None) as why]:
                absent.append((ask.clean(key), None if why is None else ask.clean(why)))
            case _:
                raise ask.Failed(ask.NOT_WHOLE, "an absent session of another form")
    return Places(
        tuple(item for item, _folder in pairs),
        {item.short: folder for item, folder in pairs},
        tuple(absent),
        view,
    )


def find_or_say(config: Config, word: str, keys: Sequence[str], days: Mapping[str, str]) -> (
    Places | int
):
    """`find`, or the exit code once what went wrong is said in one line."""
    if ask.stopped(config):
        return ask.WRONG_USE
    try:
        return find(config, keys, days)
    except menu.Refused as exc:
        print(f"Error: {ask.clean(exc.said)}", file=sys.stderr)
        return ask.WRONG_USE
    except ask.Failed as exc:
        print(f"Error: {ask.tell(config, word, exc)}", file=sys.stderr)
        return ask.NO_ANSWER
