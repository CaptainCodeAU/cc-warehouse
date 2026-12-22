"""The 0.1.13 payload parser, frozen: the reference the streaming parser must equal.

Copied from `src/cc_warehouse/parser.py` at tag v0.1.13 (#12213). It holds the
whole payload, its text and every entry at once, which is what 0.1.14 stopped
doing; its ANSWERS are the contract. Never edit it to make a test pass: a wanted
change of answer is a principal ruling, and then this file goes.
"""

import json
from typing import cast

from cc_warehouse.parser import ParsedSession, extract_text

_SUMMARY_MAX_LEN = 200
_REPLACEMENT = "\ufffd"


def _as_nonempty_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _entries_from_jsonl(text: str) -> tuple[list[dict[str, object]], int]:
    """Parse raw JSONL text into entry dicts.

    Blank lines carry no data and are neither entries nor errors. A line that
    fails to parse as JSON, or parses but is not an object, yields no entry
    and is counted as skipped (F6): every non-blank line maps to exactly one
    of {usable entry, skipped}. Pathologically deep nesting can overflow the
    interpreter stack (RecursionError) rather than raise JSONDecodeError; that
    is also unparseable-as-an-entry and counted as skipped, never left to
    crash the parser.
    """
    entries: list[dict[str, object]] = []
    skipped = 0
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (json.JSONDecodeError, RecursionError):
            skipped += 1
            continue
        if isinstance(obj, dict):
            entries.append(cast(dict[str, object], obj))
        else:
            skipped += 1
    return entries, skipped


def _entries_from_loglines(raw_entries: list[object]) -> tuple[list[dict[str, object]], int]:
    """Treat a `loglines` array like JSONL lines: each item is one logical line."""
    entries: list[dict[str, object]] = []
    skipped = 0
    for item in raw_entries:
        if isinstance(item, dict):
            entries.append(cast(dict[str, object], item))
        else:
            skipped += 1
    return entries, skipped


def _summary_candidate(entries: list[dict[str, object]]) -> str | None:
    """SPEC 8 priority: first `type: summary` line's summary field; else the
    first non-meta user message whose text does not start with '<' (task
    notifications and command output are machine text, never summaries)."""
    for entry in entries:
        if entry.get("type") == "summary":
            summary = _as_nonempty_str(entry.get("summary"))
            if summary is not None and summary.strip():
                return summary
    for entry in entries:
        if entry.get("type") != "user" or entry.get("isMeta") is True:
            continue
        message = entry.get("message")
        content: object = None
        if isinstance(message, dict):
            content = cast(dict[str, object], message).get("content")
        text = extract_text(content)
        if text and not text.startswith("<"):
            return text
    return None


def _assistant_content_is_substantive(content: object) -> bool:
    """True if an assistant message's content is real work: non-blank text or a
    tool call, never just structural/empty blocks."""
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        for block in cast(list[object], content):
            if not isinstance(block, dict):
                continue
            block_d = cast(dict[str, object], block)
            if block_d.get("type") == "tool_use":
                return True
            if block_d.get("type") == "text" and str(block_d.get("text") or "").strip():
                return True
    return False


def _has_substantial_engagement(entries: list[dict[str, object]]) -> bool:
    """SPEC 8 amendment (DESIGN 15, 2026-09-01): True once the assistant has
    produced real content (text or a tool call) in at least two separate turns.

    Only consulted when `_summary_candidate` found nothing: that signal answers
    "does this session have a good display title", a DIFFERENT question from
    "is this session worth rendering". A session started by a slash command and
    then run autonomously has no qualifying user text (command text is
    `<`-prefixed, excluded on purpose) even when the assistant did substantial
    real work afterward - the original rule hid those sessions permanently,
    with zero warning, confirmed on real archive data (a 1,010-line, 216-turn
    session among them). A single assistant turn still reads as a stub (matches
    the pre-existing `(no summary)` fixture), so the bar is two, not one."""
    seen = 0
    for entry in entries:
        if entry.get("type") != "assistant":
            continue
        message = entry.get("message")
        if not isinstance(message, dict):
            continue
        content = cast(dict[str, object], message).get("content")
        if _assistant_content_is_substantive(content):
            seen += 1
            if seen >= 2:
                return True
    return False


def _scrub_surrogates(value: object) -> tuple[object, int]:
    """Replace lone surrogates anywhere in a decoded JSON value.

    Returns (scrubbed, replaced count). Walks the decoded object rather than the
    raw text so that a WELL-FORMED astral character, which reaches json.loads as
    a proper surrogate PAIR and decodes to one legal character, is never touched.
    """
    if isinstance(value, str):
        if not any("\ud800" <= char <= "\udfff" for char in value):
            return value, 0
        out: list[str] = []
        count = 0
        for char in value:
            if "\ud800" <= char <= "\udfff":
                out.append(_REPLACEMENT)
                count += 1
            else:
                out.append(char)
        return "".join(out), count
    if isinstance(value, dict):
        scrubbed: dict[str, object] = {}
        total = 0
        for key, item in cast(dict[str, object], value).items():
            new_item, n = _scrub_surrogates(item)
            scrubbed[key] = new_item
            total += n
        return scrubbed, total
    if isinstance(value, list):
        items: list[object] = []
        total = 0
        for item in cast(list[object], value):
            new_item, n = _scrub_surrogates(item)
            items.append(new_item)
            total += n
        return items, total
    return value, 0


def _extract_entries(data: bytes) -> tuple[list[dict[str, object]], int, int, int]:
    """Route a raw payload to (entries, line_count, skipped_lines, unencodable).

    Shared by parse_session and build_conversation so the JSONL-vs-loglines
    routing has one implementation (R9): a whole-payload JSON object carrying a
    `loglines` key is parsed like JSONL over that list; ordinary JSONL routes to
    the line-by-line path because the payload as a whole does not parse as a
    single JSON object with that key (a one-line JSONL entry that itself carries
    a top-level `loglines` field is a theoretical exception to this routing).
    Malformed lines are counted (skipped_lines), never silently dropped (F6).
    """
    # utf-8-sig strips a leading UTF-8 BOM if present (and behaves exactly
    # like utf-8 otherwise), so a BOM never knocks the routing check below off
    # course (F6).
    text = data.decode("utf-8-sig", errors="replace")
    stripped = text.strip()

    whole: object | None = None
    if stripped.startswith("{"):
        try:
            whole = json.loads(text)
        except (json.JSONDecodeError, RecursionError):
            whole = None

    if isinstance(whole, dict) and "loglines" in whole:
        whole_dict = cast(dict[str, object], whole)
        raw_loglines = whole_dict["loglines"]
        if isinstance(raw_loglines, list):
            raw_entries = cast(list[object], raw_loglines)
            entries, skipped_lines = _entries_from_loglines(raw_entries)
            entries, unencodable, too_deep = _scrubbed_entries(entries)
            return entries, len(raw_entries), skipped_lines + too_deep, unencodable
        # Present but not a list: a malformed payload, not an empty one. Counted
        # so it is never indistinguishable from a genuinely empty session (F6).
        return [], 1, 1, 0

    entries, skipped_lines = _entries_from_jsonl(text)
    entries, unencodable, too_deep = _scrubbed_entries(entries)
    return entries, len(text.splitlines()), skipped_lines + too_deep, unencodable


def _scrubbed_entries(
    entries: list[dict[str, object]],
) -> tuple[list[dict[str, object]], int, int]:
    """Scrub every entry, summing what was replaced. One call site per routing
    branch, so both parse_session and build_conversation inherit it (R9).

    Returns (entries, replaced, too_deep). An entry nested deeper than the
    recursive scrub can walk is dropped and counted in too_deep, which callers
    add to skipped_lines (F6): on Python 3.14 json.loads guards the C stack,
    not the recursion limit, so such a line can DECODE and only fail here."""
    out: list[dict[str, object]] = []
    total = 0
    too_deep = 0
    for item in entries:
        try:
            scrubbed, count = _scrub_surrogates(item)
        except RecursionError:
            too_deep += 1
            continue
        out.append(cast(dict[str, object], scrubbed))
        total += count
    return out, total, too_deep


def parse_session(data: bytes) -> ParsedSession:
    """Parse a raw session payload: JSONL, or JSON with a `loglines` key.

    Malformed lines are counted (skipped_lines), never silently dropped: the
    parseable lines are still parsed even when others fail (F6).
    """
    entries, line_count, skipped_lines, unencodable = _extract_entries(data)

    session_uuid: str | None = None
    cwd: str | None = None
    slug: str | None = None
    git_branch: str | None = None
    version: str | None = None
    first_ts: str | None = None
    last_ts: str | None = None
    model: str | None = None
    ai_title: str | None = None
    custom_title: str | None = None

    for entry in entries:
        session_uuid = session_uuid or _as_nonempty_str(entry.get("sessionId"))
        cwd = cwd or _as_nonempty_str(entry.get("cwd"))
        slug = slug or _as_nonempty_str(entry.get("slug"))
        git_branch = git_branch or _as_nonempty_str(entry.get("gitBranch"))
        version = version or _as_nonempty_str(entry.get("version"))
        # A later ai-title supersedes an earlier one (the title is regenerated as
        # the conversation grows); keep the last, not the first.
        if entry.get("type") == "ai-title":
            title = _as_nonempty_str(entry.get("aiTitle"))
            if title is not None:
                ai_title = title
        # Same last-wins rule: an operator who renames a session twice meant the
        # second name.
        if entry.get("type") == "custom-title":
            chosen = _as_nonempty_str(entry.get("customTitle"))
            if chosen is not None:
                custom_title = chosen
        if model is None:
            message = entry.get("message")
            if isinstance(message, dict):
                model = _as_nonempty_str(cast(dict[str, object], message).get("model"))
        ts = _as_nonempty_str(entry.get("timestamp"))
        if ts is not None:
            if first_ts is None:
                first_ts = ts
            last_ts = ts

    candidate = _summary_candidate(entries)
    if candidate is None:
        summary = "(no summary)"
        hidden = not _has_substantial_engagement(entries)
    else:
        trimmed = candidate.strip()
        if len(trimmed) > _SUMMARY_MAX_LEN:
            summary = trimmed[: _SUMMARY_MAX_LEN - 3] + "..."
        else:
            summary = trimmed
        hidden = trimmed.lower() == "warmup"

    return ParsedSession(
        session_uuid=session_uuid,
        cwd=cwd,
        slug=slug,
        git_branch=git_branch,
        version=version,
        first_ts=first_ts,
        last_ts=last_ts,
        line_count=line_count,
        skipped_lines=skipped_lines,
        unencodable_chars=unencodable,
        summary=summary,
        hidden=hidden,
        model=model,
        ai_title=ai_title,
        custom_title=custom_title,
    )


def extract_entries(data: bytes) -> tuple[list[dict[str, object]], int, int, int]:
    return _extract_entries(data)
