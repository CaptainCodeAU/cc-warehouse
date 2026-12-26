"""The account-owner lines claude-switcher takes out of transcripts, and what two copies
of one session say apart from them. One place, because the archive's own writers, `ccw
holds` and the server's intake must all give the same answer."""

import json
from typing import cast

# claude-switcher's own definition of the line it removes (its OwnerLines.swift).
# A line of any other shape is conversation until someone says otherwise.
_OWNER_REQUIRED = frozenset({"type", "sessionId", "accountUuid", "organizationUuid"})
_OWNER_KNOWN = _OWNER_REQUIRED | {"via"}


def is_owner_line(raw: bytes) -> bool:
    if b"session-owner" not in raw:
        return False
    try:
        pairs = json.loads(raw, object_pairs_hook=tuple)
    except ValueError:
        return False
    if not isinstance(pairs, tuple):
        return False
    items = cast(tuple[tuple[str, object], ...], pairs)
    keys = [key for key, _value in items]
    return (
        len(keys) == len(set(keys))
        and _OWNER_REQUIRED <= set(keys) <= _OWNER_KNOWN
        and all(isinstance(value, str) for _key, value in items)
        and ("type", "session-owner") in items
    )


def lacks_only_owner_lines(source: bytes, archived: bytes) -> bool:
    """True when `archived` with some session-owner lines taken out is exactly
    `source`: the same bytes in the same order, and nothing in `source` that the
    archive lacks. A source line that matches is always kept, so an owner line
    still in both is not counted as missing."""
    wanted = source.split(b"\n")
    at = 0
    for line in archived.split(b"\n"):
        if at < len(wanted) and line == wanted[at]:
            at += 1
        elif not is_owner_line(line):
            return False
    return at == len(wanted)


def _lines(data: bytes) -> tuple[list[bytes], bytes]:
    """The lines that say something, account-owner lines left out, and a last line
    that has no end yet."""
    body, _, tail = data.rpartition(b"\n")
    said = [one for one in body.split(b"\n") if one and not is_owner_line(one)]
    return said, b"" if is_owner_line(tail) else tail


def has_every_line(whole: bytes, part: bytes) -> bool:
    """True when `whole` has every line of `part`, in order and as many times. A last
    line cut in half counts when the next line of `whole` starts with it."""
    if whole.startswith(part):
        return True
    said, tail = _lines(whole)
    if tail:
        said.append(tail)
    rest = iter(said)
    wanted, half = _lines(part)
    if not all(one in rest for one in wanted):
        return False
    return not half or next(rest, b"").startswith(half)


def grew_after_trimming(held: bytes, offered: bytes) -> bool:
    """True when `offered` says everything `held` says, and more. Such a copy can still
    be the smaller file: it lost its owner lines, then gained a short turn (#11540)."""
    return has_every_line(offered, held) and not has_every_line(held, offered)
