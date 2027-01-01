"""Command-line entry point for ccw / cc-warehouse (DESIGN section 7).

Slice 8 wires the `build`, `render`, and `project rename` verbs onto the shared
build orchestration (build.write_projection / build.projection_dir are the single
projection implementation, R9). Every not-yet-landed verb keeps its Phase-2 stub
behavior (Error on stderr, exit 1) until its slice lands. This module holds no write
handle and removes nothing itself: build.py owns projection removal and the store
owns the one write primitive (R2/R4 fences).
"""

import contextlib
import dataclasses
import functools
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Generator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cc_warehouse import (
    afar,
    answer,
    archive,
    ask,
    build,
    capture,
    catalog,
    compare,
    doctor,
    ended,
    holds,
    import_tree,
    intake,
    menu,
    migrate,
    notify,
    parallel,
    reconcile,
    registry,
    reindex,
    relocate,
    search,
    send,
    sending,
    session_list,
    share,
    status,
    store,
    sweep,
)
from cc_warehouse.config import (
    CAP_KEY,
    CHROME_KEYS,
    CONTENT_WORD_KEYS,
    WORD_KEYS,
    Config,
    cap_problem,
    layout_problem,
    load_config,
    word_problem,
)
from cc_warehouse.render import RenderOptions
from cc_warehouse.reports import BatchReport, ItemOutcome

# The v1 verb table (DESIGN section 7). The order is the help listing order;
# every name here must appear in `ccw -h` (test_help_lists_every_v1_verb).
_VERBS: tuple[tuple[str, str], ...] = (
    ("hook", "capture a session from a SessionEnd payload on stdin"),
    ("sweep", "import transcripts the hook missed (--source DIR)"),
    ("render", "(re)build the 4 files for --session s:<key>, or an ad-hoc <path>"),
    ("build", "rebuild projections from the catalog (--rebuild, content flags)"),
    ("migrate", "one-shot import of a legacy archive"),
    ("import", "adopt a foreign transcript tree (--from DIR)"),
    ("relocate", "move / rename a project across the external world"),
    ("project", "list / show / rename / move / merge projects"),
    ("share", "build a sanitized static site for chosen sessions"),
    ("status", "recent captures, counts, store size, last errors"),
    ("doctor", "is capture working, and if not since when"),
    ("health", "is the server's archive being kept (asks the server)"),
    ("repair", "re-render recent archive folders doctor's desync check flags"),
    ("reconcile", "list sessions on record as permanently unrecoverable"),
    ("verify", "re-hash objects and cross-check the catalog"),
    ("archive", "build (or --verify) the archive-first tree at --to DIR"),
    ("list", "write the list of session files the statistics page reads"),
    ("holds", "of `sha256 TAB path` lines on stdin, print those the archive holds"),
    ("intake", "on the server: take in what a machine sent (--at DIR)"),
    ("compare", "on the server: compare 2 archives and count the night"),
    ("reindex", "rebuild catalog.sqlite from the archive tree alone"),
    ("search", "find sessions by words, across every machine's archive (--update)"),
    ("send", "send new files to the server, and say if it holds them (--all, --dry-run)"),
    ("answer", "on the server: answer one question another machine asked"),
    ("version", "print the ccw version"),
)

# Flags a verb RECOGNISES in order to REFUSE them with its own reasoning. They
# are absent from the help (they do not work) but must not be swallowed by the
# generic unknown-flag check, because the handler's message is the useful one:
# `ccw build --since` explains that a windowed build would either delete
# out-of-window projections (R4) or emit an index that silently omits sessions,
# citing DESIGN 15 block 5. A generic "unrecognised option" would bury a
# deliberate design decision behind a typo message.
_REFUSED_FLAGS: dict[str, frozenset[str]] = {
    "build": frozenset({"--since", "--until"}),
}

_HELP_FLAGS = frozenset({"-h", "--help"})
_VERSION_FLAGS = frozenset({"-v", "--version"})


def _usage() -> str:
    """The `ccw` help text: a usage line plus every v1 verb. Printed on `-h`, on
    bare `ccw`, and (to stderr) on an unknown verb."""
    lines = ["usage: ccw <verb> [options]", "", "verbs:"]
    lines.extend(f"  {name:<9} {blurb}" for name, blurb in _VERBS)
    lines.append("")
    lines.append("run 'ccw <verb> -h' for a verb's options")
    return "\n".join(lines)


def _print_version() -> int:
    """Line 1 is always the plain version (other machines parse it); a build
    that is not its tag's release adds a second line saying so (#8550)."""
    import cc_warehouse
    from cc_warehouse import buildinfo

    for line in buildinfo.version_lines(buildinfo.read(), cc_warehouse.__version__):
        print(line)
    return 0


def _bare() -> int:
    """Bare `ccw`: a short status line (best-effort, only if a warehouse already
    exists so bare never creates one) plus the usage help. Exit 0 (DESIGN 7)."""
    try:
        config = load_config()
        if _asks(config):
            print("This machine asks the server: type `ccw status` for its state.")
            print()
        elif (config.root / "catalog.sqlite").exists():
            print(status.status_text(config))
            print()
    except Exception:  # a status readout must never make bare ccw fail
        pass
    print(_usage())
    return 0


# Content toggles: (flag stem, load_config key, VARIANT, help blurb). `--stem`
# forces on, `--no-stem` forces off (DESIGN section 8 flag tier).
#
# The variant a row reaches is a FIELD, not something recovered from the stem's
# spelling. Deriving it from a `-compact` suffix looked equivalent and was not:
# `--breadcrumbs` is compact-only without carrying the suffix, so a suffix test
# files it under the full-variant heading and tells the reader the opposite of
# the truth. It would also have no way to express "neither", which the next
# slice needs -- DESIGN 15 shared rule (d) makes chrome keys variant-agnostic,
# and block 3's truncation cap is explicitly "one cap, variant-agnostic".
#
# One table and one parser for both variants: the blocks differ only in which
# variant they reach and what they default to, and a second parser would be a
# second place for the bijection to drift. The stems ARE the bijection: flag =
# key with dashes, zero exceptions (shared rule c), so `--compact-subagents` is
# not a spelling of anything.
# The GROUP a flag is listed under. Not a variant: `_FULL` and `_COMPACT` happen
# to name variants, but `_CHROME` and `_LIMITS` name kinds of setting, and both
# are variant-agnostic without being the same thing. Slice 16 proved the
# distinction the hard way - filed under a single "not a variant" bucket, the
# truncation cap printed beneath a heading that called it an initial state the
# reader could click away, which it is not.
_FULL = "full"
_COMPACT = "compact"
_CHROME = "chrome"
_LIMITS = "limits"

_CONTENT_BOOL_FLAGS: tuple[tuple[str, str, str, str], ...] = (
    ("subagents", "subagents", _FULL, "sub-agent (sidechain) exchanges"),
    ("attachments", "attachments", _FULL, "file / plan attachments"),
    ("commands", "commands", _FULL, "slash commands the user ran"),
    ("extras", "extras", _FULL, "bridge / queue / last-prompt / agent-name events"),
    ("tool-output", "tool_output", _FULL, "structured stdout / stderr on tool results"),
    ("subagents-compact", "subagents_compact", _COMPACT, "sub-agent (sidechain) exchanges"),
    ("attachments-compact", "attachments_compact", _COMPACT, "file / plan attachments"),
    ("commands-compact", "commands_compact", _COMPACT, "slash commands the user ran"),
    (
        "extras-compact",
        "extras_compact",
        _COMPACT,
        "bridge / queue / last-prompt / agent-name events",
    ),
    ("tool-output-compact", "tool_output_compact", _COMPACT, "tool calls and their results"),
    ("breadcrumbs", "breadcrumbs", _COMPACT, "per-phase caption strips"),
)

# Value-taking content toggles: (flag stem, load_config key, variant, value list,
# help blurb). The value list belongs to the ROW: these two happen to share one
# today, but slice 15's chrome flags each take their own (small|medium|large,
# expanded|collapsed, closed|open, local|iso), and a shared constant would print
# the wrong values beside them.
#
# `--reminders` is the one pre-v1.1 flag whose stem is not its config key
# (`reminders_full`): DESIGN section 7 names that spelling explicitly, so it is a
# documented exception the 2026-08-01 bijection inherited rather than created.
_CONTENT_VALUE_FLAGS: tuple[tuple[str, str, str, str, str], ...] = (
    ("reminders", "reminders", _FULL, "{collapse|strip|show}", "system-reminder handling"),
    (
        "reminders-compact",
        "reminders_compact",
        _COMPACT,
        "{collapse|strip|show}",
        "system-reminder handling",
    ),
    # Chrome initial states (DESIGN 15 block 2). Variant-agnostic per shared rule
    # (d), so they group under `any` rather than under either variant. The legal
    # words come from config.CHROME_KEYS, which owns the frozen key map: a second
    # list of legal values here would eventually disagree with the loader's.
    *(
        (
            key.replace("_", "-"),
            key,
            _CHROME,
            "{" + "|".join(allowed) + "}",
            f"{blurb} ({default})",
        )
        for key, (allowed, default, blurb) in CHROME_KEYS.items()
    ),
    # The truncation cap (block 3). Variant-agnostic like the chrome keys, but
    # its value is a NUMBER rather than one of a word list, which is why the
    # value column belongs to the row rather than to a shared constant.
    (
        CAP_KEY.replace("_", "-"),
        CAP_KEY,
        _LIMITS,
        "N",
        "cap each rendered tool result at N characters (0 = off)",
    ),
    # Ticket 20. Filed under _FULL rather than _CHROME: the chrome keys are
    # initial states a reader can click away, this decides what is on the page
    # at all, and slice 16 recorded what filing a setting under the wrong
    # heading does to the reader. Compact welds it off, so it is full-only.
    *(
        (
            key.replace("_", "-"),
            key,
            _FULL,
            "{" + "|".join(allowed) + "}",
            f"{blurb} ({default})",
        )
        for key, (allowed, default, blurb) in CONTENT_WORD_KEYS.items()
    ),
)


def _value_flag_problem(args: Sequence[str]) -> str | None:
    """An illegal VALUE among these args, as an error message.

    Reported in table order rather than in the order the operator typed, so with
    two bad flags this names whichever key comes first here. Saying "the first"
    would be an overclaim of exactly the kind R8 exists to stop.

    Flags are validated UP FRONT and refused as a usage error, unlike a config
    file whose problems are recorded so a capture can still run (R5). The
    asymmetry is deliberate: a flag is a thing the operator just typed, so
    failing loudly costs them one retry, while a bad config file must never be
    able to stop a session being stored.
    """
    flags = _content_flags(args)
    for key in WORD_KEYS:
        value = flags.get(key)
        if value is not None:
            problem = word_problem(key, value)
            if problem is not None:
                return problem
    cap = flags.get(CAP_KEY)
    if cap is not None:
        return cap_problem(cap)
    return None


def _content_flags(args: Sequence[str]) -> dict[str, str]:
    """Content toggles parsed into a load_config flags mapping. `--x` -> on,
    `--no-x` -> off; `--reminders VALUE` and `--reminders-compact VALUE` set the
    full and compact reminder modes.

    Every comparison is exact equality, which is what keeps `--subagents` and
    `--subagents-compact` (and `--reminders` and `--reminders-compact`) from
    shadowing each other now that both spellings exist."""
    flags: dict[str, str] = {}
    for arg in args:
        for stem, key, _variant, _blurb in _CONTENT_BOOL_FLAGS:
            if arg == f"--{stem}":
                flags[key] = "1"
            elif arg == f"--no-{stem}":
                flags[key] = "0"
    for i, arg in enumerate(args):
        for stem, key, _variant, _values, _blurb in _CONTENT_VALUE_FLAGS:
            if arg == f"--{stem}" and i + 1 < len(args):
                flags[key] = args[i + 1]
            elif arg.startswith(f"--{stem}="):
                flags[key] = arg.split("=", 1)[1]
    return flags


# --- the --since / --until window (DESIGN 15 entry 2026-08-01, block 5) -----
#
# Parsing lives here because it is CLI work; share.py and sweep.py receive an
# already-resolved pair of instants and only APPLY it. That keeps one parser
# (the tracer bullet's "one shared window parser/validator") without either
# module importing the other.
#
# This is the ONE place local time is contract-correct. Rendering must never
# learn the machine's zone - slice 15 has a fence asserting that - but a date
# the operator TYPED means their calendar day, so selection reads their clock.
# The principal chose wall-clock intent over agreement with the projection
# folder names, which slice UTC days; the consequence is stated in block 5 and
# tested rather than hidden.
Window = tuple[datetime | None, datetime | None]

_BARE_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _parse_boundary(text: str, *, end_of_day: bool) -> datetime:
    """One --since / --until value as an absolute instant.

    A bare YYYY-MM-DD is the operator's LOCAL calendar day: --since takes its
    00:00:00 and --until the last instant of it, so a one-day window is
    inclusive at both ends. A naive datetime reads as local for the same reason.
    A datetime carrying an offset is taken literally, because the operator
    already said exactly which instant they meant.

    Raises ValueError on anything else. No relative forms in v1.1: "7d" and
    "yesterday" are refused rather than guessed at, since a guessed window
    silently selects the wrong sessions.
    """
    if _BARE_DATE_RE.match(text):
        day = datetime.fromisoformat(text)
        moment = day + timedelta(days=1, microseconds=-1) if end_of_day else day
        return moment.astimezone()
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo is not None else parsed.astimezone()


def _window_flags(args: Sequence[str]) -> tuple[Window, str | None]:
    """(since, until) parsed from these args, plus an error message or None.

    One-sided windows are valid; since after until is a usage error, because it
    selects nothing and is far more likely to be a typo than an intent.
    """
    values: dict[str, str] = {}
    for i, arg in enumerate(args):
        for stem in ("since", "until"):
            if arg == f"--{stem}" and i + 1 < len(args):
                values[stem] = args[i + 1]
            elif arg.startswith(f"--{stem}="):
                values[stem] = arg.split("=", 1)[1]
    bounds: dict[str, datetime | None] = {"since": None, "until": None}
    for stem, raw in values.items():
        try:
            bounds[stem] = _parse_boundary(raw, end_of_day=stem == "until")
        except ValueError:
            return (None, None), (
                f"--{stem} {raw!r} is not a date or datetime; use YYYY-MM-DD or an "
                "ISO datetime (no relative forms in v1.1)"
            )
    since, until = bounds["since"], bounds["until"]
    if since is not None and until is not None and since > until:
        return (None, None), "--since is after --until, which selects nothing"
    return (since, until), None


def in_window(first_ts: str | None, window: Window) -> bool:
    """Whether a session's R12 FIRST timestamp falls inside the window.

    The first timestamp is what every listing already presents, so selection
    counts time the way the operator already reads it. A session with no
    timestamp cannot be placed and is excluded from any bounded window.
    """
    since, until = window
    if since is None and until is None:
        return True
    if not first_ts:
        return False
    try:
        stamp = datetime.fromisoformat(first_ts.replace("Z", "+00:00"))
    except ValueError:
        return False
    if stamp.tzinfo is None:
        stamp = stamp.astimezone()
    if since is not None and stamp < since:
        return False
    return not (until is not None and stamp > until)


def _config_source(args: Sequence[str]) -> tuple[bool, Path | None]:
    """The `--no-config` / `--config PATH` global switches (Group H)."""
    no_config = "--no-config" in args
    config_path: Path | None = None
    for i, arg in enumerate(args):
        if arg == "--config" and i + 1 < len(args):
            config_path = Path(args[i + 1])
        elif arg.startswith("--config="):
            config_path = Path(arg.split("=", 1)[1])
    return no_config, config_path


def _load(args: Sequence[str], *, project_id: int | None = None) -> Config:
    """load_config honoring the content toggles and `--no-config`/`--config`
    parsed from a verb's args."""
    no_config, config_path = _config_source(args)
    return load_config(
        flags=_content_flags(args),
        no_config=no_config,
        config_path=config_path,
        project_id=project_id,
    )


def _wants_help(args: Sequence[str]) -> bool:
    return any(a in _HELP_FLAGS for a in args)


def _verb_help(verb: str, specific: tuple[tuple[str, str], ...], *, content: bool) -> str:
    """Per-verb help: verb-specific options, then (for build/render) the shared
    content toggles and the config-source switches.

    The toggles are GROUPED by the variant they reach, which shared rule (c)
    explicitly allows ("help text may group flags for readability") as long as no
    flag is respelled. Every stem below is printed exactly as the parser accepts
    it, straight out of the same tables.
    """
    lines = [f"usage: ccw {verb} [options]", ""]
    for name, blurb in specific:
        lines.append(f"  {name:<28} {blurb}")
    if content:
        groups = (
            (_FULL, "content, full variants (default on; --no-X drops it):"),
            (_COMPACT, "content, compact variant (default off; --X adds it):"),
            (_CHROME, "page chrome (initial state only; the reader's own clicks win after that):"),
            (_LIMITS, "limits (opt-in; off unless set):"),
        )
        for variant, heading in groups:
            lines.append("")
            lines.append(heading)
            for stem, _key, row_variant, blurb in _CONTENT_BOOL_FLAGS:
                if row_variant == variant:
                    lines.append(f"  --[no-]{stem:<21} {blurb}")
            for stem, _key, row_variant, values, blurb in _CONTENT_VALUE_FLAGS:
                if row_variant == variant:
                    lines.append(f"  {f'--{stem} {values}':<28} {blurb}")
    lines.append("")
    lines.append("config:")
    lines.append(f"  {'--config PATH':<28} read one config file instead of the usual two")
    lines.append(f"  {'--no-config':<28} ignore config files (defaults + env + flags only)")
    return "\n".join(lines)


def _read_payload() -> dict[str, object]:
    """Parse and validate the SessionEnd JSON payload from stdin (SPEC section 2.6).

    Raises on an empty, non-JSON, non-object, or transcript_path-less payload; the hook
    turns any raise into an error notification and a clean exit (never-raise, F7)."""
    decoded = json.loads(sys.stdin.read())
    if not isinstance(decoded, dict):
        raise ValueError("SessionEnd payload is not a JSON object")
    payload = cast(dict[str, object], decoded)
    transcript = payload.get("transcript_path")
    if not isinstance(transcript, str) or not transcript:
        raise ValueError("SessionEnd payload has no transcript_path")
    return payload


def _str_field(payload: dict[str, object], key: str) -> str | None:
    value = payload.get(key)
    return value if isinstance(value, str) and value else None


def _spawn_render(short: str) -> None:
    """Spawn the detached render child (SPEC section 2.5): start_new_session, all stdio to
    DEVNULL, `ccw render --session s:<key>`. Capture never waits on the child; the child
    stays a stub until slice 8. Best-effort: an OS spawn failure (EAGAIN/ENOMEM/missing
    executable) is swallowed so a spawn failure never turns a stored capture into a
    reported error (DESIGN section 12)."""
    try:
        subprocess.Popen(
            [sys.executable, "-m", "cc_warehouse", "render", "--session", f"s:{short}"],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        return


def _spawn_send() -> bool:
    """Start the send of a session that ended (#11540), detached like `_spawn_render`.
    Only with a `[send]` table; it decides for itself whether to send now. Whether it
    was started."""
    try:
        config = load_config()
        if sending.is_off(config):
            return False
        subprocess.Popen(
            [sys.executable, "-m", "cc_warehouse", "send", "--after-session"],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        return False
    return True


def _spawn_companions(short: str, transcript_path: Path) -> bool:
    """Spawn the detached companions child (ticket 37 Part B): same shape as
    `_spawn_render` just above - start_new_session, all stdio to DEVNULL,
    `ccw companions --session s:<key> --transcript <path>`. Returns whether the
    child was started, because with an archive configured that child owns
    spawning the render (`_report_capture`), so a failed spawn means the caller
    must spawn the render itself.

    A KEY, NOT A PAYLOAD, same reasoning as the render child's `s:<short>`:
    `notify._spawn_notify_helper`'s `--record <json>` idiom passes the whole
    record on argv and would hit ARG_MAX for a work list this size. The child
    re-opens the catalog and re-derives everything else (label, session_uuid,
    project_id) from `short` alone - the one thing it CANNOT re-derive is
    which transcript to read sidecars beside (`sidecars.locate` anchors on
    `transcript_path.parent`, and the catalog stores no path), so that is the
    one extra argument this child needs that the render child does not.

    Best-effort, exactly like `_spawn_render`: an OS spawn failure must never
    turn a stored capture into a reported error (DESIGN section 12)."""
    try:
        subprocess.Popen(
            [
                sys.executable,
                "-m",
                "cc_warehouse",
                "companions",
                "--session",
                f"s:{short}",
                "--transcript",
                str(transcript_path),
            ],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        return False
    return True


def _reveal_target(config: Config, short: str | None) -> str:
    """The folder the open-folder opt-in should show for this capture.

    THE DEFECT THIS CLOSES, measured on the real warehouse 2026-08-04. This
    branch revealed `<root>/projections` unconditionally. That directory stopped
    existing the day `keep_projections = false` was set, and `notify.open_folder`
    is a fire-and-forget Popen whose failures are swallowed by design, so the
    reveal silently did nothing. Silence is exactly what the feature being OFF
    looks like, so there was no way to tell the two apart (F6).

    It also made the two branches disagree: a fresh capture reveals the session's
    own archive folder, via the render child, while an unchanged re-fire revealed
    a top-level directory. Same opt-in, two answers, one of them pointing at
    nothing. R9 says they should give one answer, and the session folder is the
    right one because the archive folder IS the deliverable.

    The no-archive case is deliberately UNCHANGED: without `archive_root` the
    vault-era layout is still in use and `projections/` is still the right place.
    This narrows the behaviour rather than replacing it.

    Never raises: it runs on the hook path, and DESIGN 12 makes every sink
    best-effort. A lookup that fails degrades to the old answer rather than
    costing a capture.
    """
    if config.archive_root is not None and short:
        try:
            conn = catalog.open_catalog(config.root)
            try:
                head = build.head_for_short(conn, short, config)
            finally:
                conn.close()
            if head is not None:
                return str(
                    build.archive_dir(
                        config.archive_root,
                        head.label,
                        head.first_ts,
                        head.session_uuid,
                        config.archive_timezone,
                        fallback_stem=build.session_stem(head.session_uuid, head.short),
                    )
                )
        except Exception:  # noqa: BLE001 - a reveal may never fail a capture
            pass
    return str(config.root / "projections")


def _report_capture(
    config: Config,
    result: capture.CaptureResult,
    transcript_path: Path,
    session_uuid: str | None = None,
) -> str:
    """Emit notifications for a completed capture per its action (DESIGN sections 4, 12),
    and return a one-line, stable outcome string (ticket 42 #7).

    A duplicate SessionEnd invocation is silent (no sink fires). A fresh `stored` capture
    spawns the companions child (ticket 37 Part B), which spawns the render child once
    its copying is over (see the comment at the spawn below), and reports ok;
    the network POSTs leave via the detached notify-only helper (notify.report), never
    inline on the hook. An unchanged re-fire reports skipped_unchanged (silent by default)
    and honors the open-folder opt-in. An error reports error. Every sink is best-effort
    and cannot fail capture.

    `transcript_path` is the source path the companions child needs to locate sidecars
    beside (see `_spawn_companions`'s docstring); the sole caller is `_run_hook`, the only
    place `capture.capture_transcript` is called with `defer_companions=True`.

    `session_uuid` (ticket 42 #5) is the payload's own `session_id`, passed through only
    for the `error` case: a `stored`/`skipped_unchanged` result already has a real catalog
    identity in `short`, so only a capture that never reached the catalog needs this to be
    reconcilable later against the source tree, the archive, and the catalog.

    The returned string is what `_run_hook` prints to stdout so `ccw-hook.py`'s wrapper can
    log the REAL outcome instead of treating exit 0 as proof of success (ticket 42 #7,
    Finding A: measured 2026-09-09, `ccw-hook.log` had never once written `error` in 1,238
    rows across its whole history, because the wrapper decides ok-vs-error purely on
    `ccw hook`'s exit code, and this codepath's own `error` result deliberately never sets
    that to non-zero -- R5/R10, a batch/hook caller must be told, never crashed). This was
    always computable from `result.action`; it was just never surfaced."""
    if result.action == "duplicate-invocation":
        return "duplicate-invocation"
    short = result.short or None
    if result.action == "error":
        notify.report(
            config,
            notify.NotifyEvent(
                "error", short, None, result.detail, result.elapsed_ms, session_uuid
            ),
        )
        return f"error: {result.detail}"
    if result.action == "skipped_unchanged":
        notify.report(
            config,
            notify.NotifyEvent(
                "skipped_unchanged", short, result.detail or None, "unchanged", result.elapsed_ms
            ),
        )
        if config.open_folder:
            notify.open_folder(config, _reveal_target(config, short))
        return "skipped_unchanged"
    # stored: a successful new capture. Both children are spawned INDEPENDENTLY of any
    # sink (a log or webhook failure must never suppress rendering or archiving
    # companions); every spawn and notify.report are best-effort and neither can fail
    # the capture (DESIGN section 12).
    #
    # COPY, THEN RENDER (principal ruling 2026-09-29, W-20260929-A59). The render
    # child's manifest lists the session folder's companion dirs as they stand when
    # it runs, so starting it beside the companions child let it record a
    # half-copied dir: live on 2026-09-28 a manifest named the copier's own
    # `.<name>.<random>.tmp` file and `ccw doctor` FAILed. With an archive, the
    # companions child spawns the render when its copying is over
    # (`_run_companions`), and the hook spawns it only when that child could not
    # be started. With no archive there is no folder to wait for, so the render
    # starts at once as before. Pinned by tests/test_render_after_companions.py.
    if config.archive_root is None:
        _spawn_render(result.short)
        _spawn_companions(result.short, transcript_path)
    elif not _spawn_companions(result.short, transcript_path):
        _spawn_render(result.short)
    notify.report(
        config,
        notify.NotifyEvent("ok", short, result.detail or None, "captured", result.elapsed_ms),
    )
    return "ok: captured"


def _report_send(
    config: Config, started: bool, transcript_path: Path, session_uuid: str | None
) -> str:
    """What a session's end came to where the machine only sends (#11540, stage 3), logged
    and as one line. A send looks only in its own homes, so a session it would never find
    is an error here, where today's hook takes one from anywhere. No path is named: the
    line goes to the sinks too."""
    place = Path(os.path.abspath(transcript_path))
    projects = [home.path / send.PROJECTS_DIR for home in sending.homes(config)[0]]
    problem = None
    if not started:
        problem = "its send could not start; the next send of any kind brings it"
    elif not transcript_path.is_file():
        problem = "the session's file is missing, so there is nothing to send"
    elif not any(place.is_relative_to(os.path.abspath(one)) for one in projects):
        problem = "this session is in a folder that is not sent; name it in extra_sources"
    status, message = ("ok", SEND_STARTED) if problem is None else ("error", problem)
    notify.report(
        config, notify.NotifyEvent(status, None, None, message, None, session_uuid)
    )
    return f"{status}: {message}"


SEND_STARTED = "its send has started"


def _run_hook() -> int:
    """`ccw hook`: run the SessionEnd capture pipeline; always exit 0 (never-raise, F7).

    A kill switch (CCW_SKIP_HOOK) no-ops. An invalid payload, a missing transcript, or any
    unexpected failure becomes an error notification and a clean exit with nothing stored
    and no traceback on stderr (SPEC section 2.6).

    Ticket 42 #7: prints ONE outcome line to stdout before returning, always 0 -- SPEC
    2.6/F7 is unchanged, this never becomes the exit code. `ccw-hook.py`'s wrapper decided
    ok-vs-error purely on the exit code, so a graceful `error` result (an unreadable
    transcript, a stuck lock -- R5/R10's whole point is that these must NOT raise) has
    always logged as `ok` in `ccw-hook.log`. Measured 2026-09-09: 1,238 real rows, zero
    ever said `error`. Nothing in `contract/SPEC.md` locks this verb's stdout as empty;
    the wrapper already discards stdout on the ok path today, so this is additive."""
    config: Config | None = None
    # Ticket 42 #5: hoisted above the try so the except block below can still name the
    # session when the failure happens after the payload was read but before capture
    # returns -- previously only the risky block's own locals had it, so the top-level
    # except (the one boundary that catches literally anything) always logged `error`
    # with no session identity at all.
    session_id: str | None = None
    transcript_path: Path | None = None
    outcome = "ok: captured"
    try:
        config = load_config()
        if config.skip_hook:
            # Ticket 24.7: a silent no-op here is indistinguishable from a healthy
            # capture with nothing to do. Report it (log-only, like
            # skipped_unchanged) so an operator who left CCW_SKIP_HOOK=1 set can
            # tell the difference from the audit trail.
            notify.report(
                config,
                notify.NotifyEvent("skipped_disabled", None, None, "CCW_SKIP_HOOK=1", None),
            )
            outcome = "skipped_disabled"
        elif config.send_only:
            # First, so that nothing about this one session can stop the others' send.
            started = _spawn_send()
            payload = _read_payload()
            transcript_path = Path(str(payload["transcript_path"]))
            session_id = _str_field(payload, "session_id")
            outcome = _report_send(config, started, transcript_path, session_id)
        else:
            payload = _read_payload()
            transcript_path = Path(str(payload["transcript_path"]))
            session_id = _str_field(payload, "session_id")
            result = capture.capture_transcript(
                config,
                transcript_path,
                session_id=session_id,
                cwd=_str_field(payload, "cwd"),
                defer_companions=True,
            )
            outcome = _report_capture(config, result, transcript_path, session_id)
    except Exception as exc:  # never-raise into the harness (SPEC 2.6 / F7)
        outcome = f"error: {exc!r}"
        if config is not None:
            try:
                notify.report(
                    config,
                    notify.NotifyEvent("error", None, None, repr(exc), None, session_id),
                )
            except Exception:
                pass
    print(outcome)
    return 0


def _sweep_source(args: Sequence[str]) -> tuple[Path | None, str | None]:
    """Resolve the optional `--source DIR` / `--source=DIR` override for `ccw sweep`.

    Returns (source, error). No `--source` at all yields (None, None): the sweep uses the
    default ~/.claude/projects. A `--source` present but with a MISSING, EMPTY, or flag-like
    (starts with "-") value yields (None, message): the caller reports the usage error and
    refuses to sweep rather than silently targeting a tree the operator did not name (R5).
    Deliberately a hand-rolled parser rather than argparse: `sweep` takes exactly this one
    option, and the Group-A content flags slice 13 added apply to `build` and `render`, not
    here (DESIGN section 7)."""
    raw: str | None = None
    seen = False
    for i, arg in enumerate(args):
        if arg == "--source":
            raw = args[i + 1] if i + 1 < len(args) else None
            seen = True
            break
        if arg.startswith("--source="):
            raw = arg[len("--source=") :]
            seen = True
            break
    if not seen:
        return None, None
    if raw is None:
        return None, "sweep: --source requires a directory (no value given)"
    if not raw or raw.startswith("-"):
        return None, f"sweep: --source requires a directory, got {raw!r}"
    return Path(raw), None


def _sweep_limit(args: Sequence[str]) -> tuple[int | None, str | None]:
    """Resolve the optional `--limit N` / `--limit=N` cap on `ccw sweep`
    (ticket 28.3): exercise a slice of a large source tree instead of walking
    the whole thing. Mirrors `_sweep_source`'s shape: no `--limit` at all is
    (None, None); a missing, non-numeric, or non-positive value is a usage
    error rather than a silent 0-item run or an unbounded one (R5)."""
    raw: str | None = None
    seen = False
    for i, arg in enumerate(args):
        if arg == "--limit":
            raw = args[i + 1] if i + 1 < len(args) else None
            seen = True
            break
        if arg.startswith("--limit="):
            raw = arg[len("--limit=") :]
            seen = True
            break
    if not seen:
        return None, None
    if raw is None:
        return None, "sweep: --limit requires a whole number (no value given)"
    try:
        value = int(raw)
    except ValueError:
        return None, f"sweep: --limit requires a whole number, got {raw!r}"
    if value <= 0:
        return None, f"sweep: --limit requires a whole number > 0, got {value}"
    return value, None


def _run_sweep(args: Sequence[str]) -> int:
    """`ccw sweep`: capture transcripts the hook missed under a locks/sweep lock.

    A malformed `--source` is a usage error that refuses to sweep (R5). A live lock holder
    is a distinct refusal that is NOT counted as a batch item. Otherwise prints an end
    report naming every failed item (R10) and returns non-zero when any item failed, 0
    otherwise (R5/R10)."""
    source, source_error = _sweep_source(args)
    if source_error is not None:
        print(source_error, file=sys.stderr)
        return 2
    limit, limit_error = _sweep_limit(args)
    if limit_error is not None:
        print(limit_error, file=sys.stderr)
        return 2
    if "--ended" in args:
        return _run_sweep_ended(args)
    window, problem = _window_flags(args)
    if problem is not None:
        print(f"Error: {problem}", file=sys.stderr)
        return 1
    keep = functools.partial(in_window, window=window) if window != (None, None) else None
    quiet = "--quiet" in args
    config = load_config()
    if "--dry-run" in args:
        # A rehearsal, not a run. sweep.plan takes no lock and opens the catalog
        # read-only, so a dry-run on a warehouse that does not exist yet leaves
        # it that way (ticket 23; test_dry_run_on_a_fresh_root_creates_no_warehouse).
        # An archive folder a real run would refuse is refused here too, in the same
        # words: a plan for a run that cannot happen is a false answer (#1663).
        refused = archive.root_refusal(config)
        if refused is not None:
            for outcome in refused.outcomes:
                print(f"sweep refused: {outcome.detail}", file=sys.stderr)
            return 1
        planned = BatchReport(
            tuple(
                outcome
                for walk in _sweep_walks(config, source)
                for outcome in sweep.plan(config, walk, keep, limit=limit).outcomes
            )
        )
        failures = planned.failures
        for outcome in failures:
            detail = outcome.detail or outcome.action
            print(f"sweep failed: {outcome.item}: {detail}", file=sys.stderr)
        if not quiet:
            for outcome in planned.outcomes:
                if outcome.action == "would-archive-sidecars" and outcome.detail:
                    # Which sidecars, so a dry run can be checked against a census
                    # of the source tree (record #10228).
                    print(f"  {outcome.action}: {outcome.item} ({outcome.detail})")
                elif outcome.action.startswith("would-"):
                    print(f"  {outcome.action}: {outcome.item}")
            would_store = sum(1 for o in planned.outcomes if o.action == "would-store")
            # Sub-agents never get a catalog row, so they are never "known":
            # counted apart, they no longer read as sessions to store (#8701).
            subagents = sum(
                1 for o in planned.outcomes if o.action == sweep.WOULD_CHECK_SUBAGENT
            )
            print(
                f"sweep --dry-run: {len(planned.outcomes)} items, "
                f"{would_store} would be stored, {subagents} sub-agent(s) to check, 0 written"
            )
        return 1 if failures else 0
    started = time.monotonic()
    started_at = datetime.now(UTC)
    _log_sweep_started(config)
    with _crash_logged(config, "sweep", started):
        return _sweep_body(config, source, keep, limit, started, started_at)


def _sweep_walks(config: Config, source: Path | None) -> list[Path | None]:
    """The projects folders one `ccw sweep` walks, in order.

    An explicit `--source` is exactly that folder. Otherwise the default
    (`None`, meaning `~/.claude/projects`) and then each `extra_sources` folder
    (W-20261015-A01). A listed folder that does not exist walks as empty (R5)."""
    if source is not None:
        return [source]
    return [None, *config.extra_sources]


def _sweep_body(
    config: Config,
    source: Path | None,
    keep: Callable[[str | None], bool] | None,
    limit: int | None,
    started: float,
    started_at: datetime,
) -> int:
    """`ccw sweep`'s run after its start line (see `_run_sweep`)."""
    # A missing or unproven archive root refuses the whole run before any work
    # (ticket 44a). Checked HERE as well as inside sweep.sweep so the run is
    # logged as a refusal: as an item count ("1 items, 0 stored, 1 failed") it
    # read as a run that finished with one failure, which the start-up hook
    # softens to a WARNING (review of 71d5aec, 2026-10-10).
    refused = archive.root_refusal(config)
    if refused is not None:
        detail = refused.outcomes[0].detail or "archive root refused"
        print(f"sweep refused: {detail}", file=sys.stderr)
        _end_refused(config, "sweep", detail, started)
        return 1
    # One sweep per projects folder, then ONE build below: the build's check of
    # every archive folder is most of a night's cost on the share, so a second
    # home must not pay for it twice (W-20261015-A01). A refusal or a lost root
    # ends the walk; the next night picks up whatever it left.
    outcomes: list[ItemOutcome] = []
    for walk in _sweep_walks(config, source):
        part = sweep.sweep(config, walk, keep, limit=limit)
        outcomes.extend(part.outcomes)
        if any(o.action in (sweep.LOCK_HELD_ACTION, archive.ROOT_LOST) for o in part.outcomes):
            break
    report = BatchReport(tuple(outcomes))
    if any(outcome.action == sweep.LOCK_HELD_ACTION for outcome in report.outcomes):
        # Ticket 42 #2: a refusal that leaves no trace is exactly what ticket 41 had to
        # reconstruct by hand -- log it before returning, same as a real run below.
        # Gavin, cc-warehouse 6c823e76 Q1: A (17 Dec 2026, #11323): another sweep
        # already running is a skip, not a failure, so it exits 0. Exit 2 here made
        # launchd's last exit read as failing for a whole day on 3 screens. A sweep
        # that really stalls is still caught by ccw doctor's `overdue` and `sweep`
        # lines. The capture.jsonl summary keeps its "refused: lock held" wording,
        # which doctor reads as the end of this invocation.
        skipped = "skipped: another sweep is running (lock held by a live holder)"
        print(f"sweep {skipped}", file=sys.stderr)
        elapsed = _elapsed_since(started)
        _log_run_summary(config, "sweep", "error", "refused: lock held by a live holder", elapsed)
        _print_run_line(config, f"sweep: {skipped}", elapsed)
        return 0
    failures = report.failures
    for outcome in failures:
        print(f"sweep failed: {outcome.item}: {outcome.detail or outcome.action}", file=sys.stderr)
    # W-20261002-A72: a root that vanished mid-run and never came back is ONE
    # line, not a failure per item it left; a pause it came back from is
    # counted in the summary below, and each one is already in capture.jsonl.
    lost = [o for o in report.outcomes if o.action == archive.ROOT_LOST]
    paused = [o for o in report.outcomes if o.action == archive.ROOT_PAUSED]
    for outcome in lost:
        print(f"sweep stopped: {outcome.detail}", file=sys.stderr)
    items = len(report.outcomes) - len(lost) - len(paused)
    stored = sum(1 for outcome in report.outcomes if outcome.action == "stored")
    # PROJECT WHAT WE JUST STORED. Found on real data 2026-08-04: the scheduled
    # sweep rescued 642 sessions with zero failures, and `ccw archive --verify`
    # then reported 3,194 problems because 721 folders held a conversation and
    # none of the five generated files. The hook renders by spawning a detached
    # child and only `_run_hook` ever calls it, so a swept session was stored and
    # unreadable, which inverts the archive-first premise.
    #
    # `build.build` rather than a second renderer here (R9): it is incremental,
    # it already mirrors into the archive, and it prunes nothing outside
    # projections/. One detached child per item is not an option at this scale;
    # this sweep would have spawned 2,064 processes.
    #
    # TICKET 38: a BACK-FILL stores zero sessions. This condition used to be
    # `if stored:` alone, so a sweep that copied 1,067 sidecar directories would
    # skip the build entirely and no manifest would ever list what had just
    # arrived - and that listing is the only thing making a later deletion of
    # those files detectable.
    archived_sidecars = sum(
        1 for outcome in report.outcomes if outcome.action in sweep.SIDECAR_ARCHIVED_ACTIONS
    )
    # A STOPPED run skips the build and the coverage record: the root they
    # write into is the thing that is missing, and the next sweep that stores
    # anything builds every head that is not current, these included.
    #
    # OWED (28 Nov 2026): a hook capture the archive refused (a box's empty
    # mount point between sweeps) is in the vault and the catalog but not the
    # archive, and this sweep skips its hash, so it stores 0. The owed record
    # (archive.archive_owed) makes the build run for it; the build mirrors
    # every head whose folder is not current. Not "always build": the build's
    # check of every folder is most of a night's cost on the share.
    owed = config.archive_root is not None and archive.archive_owed(config.root)
    unfiled: int | None = None
    held = 0
    if not lost and (stored or archived_sidecars or owed):
        build_started = datetime.now(UTC)
        # cc-warehouse #8701: re-hash only the folders a writer marked since the
        # last recorded check. Failed marks from this run are logged FIRST, so
        # `dirty_folders` sees them and answers None (the full check).
        _log_mark_failures(config)
        recheck = (
            archive.dirty_folders(config.root, config.archive_root)
            if config.archive_root is not None
            else None
        )
        build_report = build.build(
            config,
            root_guard=archive.RootGuard(config, "sweep-triggered build"),
            recheck_only=recheck,
        )
        build_failures = build_report.failures
        for outcome in build_failures:
            print(f"sweep: projection failed: {outcome.item}: {outcome.detail}", file=sys.stderr)
            _log_build_failure(config, outcome, "sweep-triggered build")
        failures = failures + build_failures
        build_lost = [o for o in build_report.outcomes if o.action == archive.ROOT_LOST]
        for outcome in build_lost:
            print(f"sweep stopped: projection: {outcome.detail}", file=sys.stderr)
        lost += build_lost
        paused += [o for o in build_report.outcomes if o.action == archive.ROOT_PAUSED]
        # Heads whose folder is still not current: a failed head, or one held
        # for `ccw repair`. The heartbeat carries the count, so a sweep never
        # reads as good over sessions the archive lacks (red-team R1).
        unfiled = sum(
            1 for o in build_report.outcomes if o.action in ("error", build.HELD)
        )
        held = sum(1 for o in build_report.outcomes if o.action == build.HELD)
        # A build that found its lock held built nothing: it is not recorded,
        # and `unfiled` carries the last count (review finding 3). A build that
        # ran IS recorded even when a head failed: the failure is counted in
        # `unfiled` and retried by `ccw repair` or the next build, and one head
        # that always fails must not make every night an owed night, with a
        # stat on the share per session (review finding 5).
        build_ran = not any(o.action == build.BUILD_LOCK_HELD for o in build_report.outcomes)
        if not build_ran:
            unfiled = None
        if config.archive_root is not None and not build_lost and build_ran:
            try:
                archive.mark_built(config.root, build_started)
            except OSError as exc:
                # Not fatal: the next sweep builds once more than it needs to.
                print(f"sweep: {archive.BUILT_FILE}: not recorded: {exc}", file=sys.stderr)
            try:
                # The build's START, so a mark made while it ran stays newer.
                archive.mark_checked(config.root, build_started)
            except OSError as exc:
                # Not fatal: the next build runs the full check on every head.
                print(f"sweep: {archive.CHECKED_FILE}: not recorded: {exc}", file=sys.stderr)
    if lost and config.archive_root is not None and (stored or archived_sidecars):
        # What this run stored has no pages yet, and the next sweep skips its hash: it
        # must build even if it stores nothing itself (#1696).
        archive.mark_owed(config.root, datetime.now(UTC))
    # TICKET 44b, and LAST for a reason: the two corpus-wide coverage figures
    # `ccw doctor` used to walk the whole archive for at every SessionStart are
    # measured here, once per sweep, AFTER the build above has rendered the
    # manifests they read. The sweep is the batch job that already pays for a
    # full listing; doctor reads the record with its age. A failure is one
    # named line and a failed item (R10), never a lost sweep.
    if config.archive_root is not None and not lost:
        try:
            status.write_coverage(config, source)
        except OSError as exc:
            detail = f"coverage not recorded: {exc}"
            print(f"sweep: {status.COVERAGE_NAME}: {detail}", file=sys.stderr)
            failures = failures + (ItemOutcome(status.COVERAGE_NAME, "error", detail),)
    # THE HEARTBEAT (Network_Plan close.md item 6): after a sweep that kept
    # its root, so `ccw doctor` can tell a machine that is off from one whose
    # share is away. Never fails the sweep.
    if config.archive_root is not None and not lost:
        sweep.write_heartbeat(
            config,
            items=items,
            stored=stored,
            failed=len(failures),
            unfiled=unfiled,
            started_at=started_at,
        )
    sidecar_note = f", {archived_sidecars} with sidecars" if archived_sidecars else ""
    pause_note = (
        f", paused {len(paused)} time(s) waiting for the archive root" if paused else ""
    )
    summary = (
        f"{items} items, {stored} stored{sidecar_note}, {len(failures)} failed{pause_note}"
        + (f", {held} held for repair" if held else "")
    )
    if lost:
        summary += "; stopped: " + "; ".join(o.detail for o in lost)
    # Ticket 42 #2: written REGARDLESS of --quiet, matching _log_repair_outcome's own
    # contract -- --quiet never drops the durable record.
    elapsed = _elapsed_since(started)
    _log_run_summary(config, "sweep", "error" if failures or lost else "ok", summary, elapsed)
    # One dated line, printed even under --quiet (Gavin, 2026-10-10,
    # W-20261010-A12): --quiet drops every other stdout line, so the scheduled
    # job's log gains exactly one line per run that says when and how it went.
    # Failures are already on stderr above, and the exit code is untouched.
    _print_run_line(config, f"sweep: {summary}", elapsed)
    return 1 if failures or lost else 0


def _parse_notify_record(args: Sequence[str]) -> dict[str, object] | None:
    """Extract the `--record <json>` event handed to the detached notify helper."""
    try:
        raw = args[args.index("--record") + 1]
    except (ValueError, IndexError):
        return None
    try:
        decoded = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(decoded, dict):
        return None
    return cast(dict[str, object], decoded)


def _spoken_label(config: Config, short: object) -> str:
    """The project label to SAY for a capture, looked up from the catalog.

    The record's own `project` field carries the RESOLUTION SOURCE
    (`payload_cwd` / `jsonl_cwd` / `transcript_dir`), not a label, so it cannot
    be spoken. It is looked up here rather than corrected at the source on
    purpose: that field is on the durable audit line AND on every webhook
    payload, so changing what it means is its own decision with its own blast
    radius, not something to smuggle in alongside a voice sink.

    Runs in the DETACHED helper, never on the hook's critical path, so one extra
    read-only catalog open costs the operator nothing. Degrades to a neutral
    phrase rather than raising: a sink may not fail (DESIGN 12).
    """
    if not short:
        return "an unnamed project"
    try:
        conn = catalog.open_catalog(config.root)
        try:
            row = conn.execute(
                "SELECT p.label FROM session s JOIN project p ON p.id = s.project_id"
                " WHERE s.short = ? LIMIT 1",
                (str(short),),
            ).fetchone()
        finally:
            conn.close()
        if row and row[0]:
            return str(row[0])
    except Exception:  # noqa: BLE001 - a sink may never fail a capture
        pass
    return "an unnamed project"


def _voice_line(config: Config, record: Mapping[str, object]) -> str | None:
    """The sentence to speak for one capture record, or None to stay silent.

    Ported from the frozen specimen's `report()`: stored and failed speak, an
    unchanged re-fire does not. Keeping the decision in ONE function, driven by
    `notify.SPEAKING_STATUSES`, is what makes "what should speak, and when" a
    thing that can be changed by editing a set rather than by hunting call sites.
    """
    status = str(record.get("status") or "")
    if status not in notify.SPEAKING_STATUSES:
        return None
    if status == "error":
        reason = str(record.get("message") or "").strip() or "unknown error"
        return f"Transcript capture failed. {reason}"
    if record.get("message") == SEND_STARTED:
        return "Transcript saved. Its send has started."
    return f"Transcript captured to {_spoken_label(config, record.get('session'))}"


def _run_notify(args: Sequence[str]) -> int:
    """Hidden `ccw notify` verb: the detached notify-only helper (DESIGN section 12).

    Spawned fire-and-forget by the hook so the webhook POSTs stay off the capture
    critical path. Re-loads config from the inherited CCW_ROOT, then POSTs each opted-in
    sink best-effort. Never raises into anything (it is detached); always exits 0."""
    record = _parse_notify_record(args)
    if record is None:
        return 0
    try:
        config = load_config()
    except Exception:
        return 0
    notify.post_webhooks(config, record)
    line = _voice_line(config, record)
    if line is not None:
        notify.speak(config, line)
    return 0


def _log_build_failure(config: Config, outcome: ItemOutcome, via: str) -> None:
    """Append one durable capture.jsonl record for one build failure (ticket 35).

    `build.build()`'s per-item failures only ever reached stdout/stderr before this
    -- durable exactly when the caller happened to be redirected to a file (true
    for the `ccw-sweep`/`ccw-archive` launchd jobs, false for any manual `ccw
    build`). Matches this project's established `append_log` convention
    (capture.py's `_log_stage_failure`, `__main__.py`'s `_log_crash`): the SAME
    six-field schema, the extra context (which entry point) folded into
    `message` rather than a new JSON key, so nothing that reads capture.jsonl
    today needs to change. Best-effort like every other notify sink: a logging
    failure here must never turn a working build into a failing one."""
    try:
        notify.append_log(
            config,
            {
                "at": datetime.now(UTC).isoformat(),
                "status": "error",
                "session": outcome.item,
                "project": None,
                "message": f"{via} failed: {outcome.detail or outcome.action}",
                "elapsed_ms": None,
            },
        )
    except Exception:
        return


def _log_repair_outcome(config: Config, status: str, session: str | None, message: str) -> None:
    """Append one durable capture.jsonl record for one `ccw repair` outcome
    (ticket 35), fixed or still-broken alike.

    Written REGARDLESS of `--quiet`: quiet only drops the human-readable stdout
    summary (matching `ccw sweep`'s own established contract -- see `_run_sweep`'s
    docstring), never the durable record. Before this, a scheduled repair run
    that silently FIXED a real problem left no trace anywhere that it had ever
    run, let alone what it fixed -- "it worked" was strictly less recoverable
    than "it failed" (which at least reached stderr). Same schema and
    best-effort contract as `_log_build_failure`."""
    try:
        notify.append_log(
            config,
            {
                "at": datetime.now(UTC).isoformat(),
                "status": status,
                "session": session,
                "project": None,
                "message": f"repair: {message}",
                "elapsed_ms": None,
            },
        )
    except Exception:
        return


def _elapsed_since(started: float) -> int:
    """Whole milliseconds since a `time.monotonic()` reading, never negative."""
    return max(0, int((time.monotonic() - started) * 1000))


def _took(elapsed_ms: int) -> str:
    """A run's length for a person: 0.4 s, 12 s, 1 min 5 s, 2 h 4 min."""
    elapsed_ms = max(0, elapsed_ms)
    seconds = elapsed_ms // 1000
    if elapsed_ms < 10_000:
        return f"{elapsed_ms // 100 / 10:.1f} s"
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        return f"{seconds // 60} min {seconds % 60} s"
    return f"{seconds // 3600} h {seconds % 3600 // 60} min"


def dated_run_line(at: datetime, zone: str, message: str, elapsed_ms: int) -> str:
    """The one human line a scheduled job prints as it ends (W-20261010-A12,
    Gavin's Q9 ruling (b)): 12-hour local time in the archive's zone, the run
    summary, and how long it took. It lands in the job's own launchd log,
    which stacks runs with no timestamps of their own. No tool parses it."""
    when = at.astimezone(ZoneInfo(zone)).strftime("%-I:%M %p %a %-d %b")
    return f"{when}: {message}, took {_took(elapsed_ms)}"


def _print_run_line(config: Config, message: str, elapsed_ms: int) -> None:
    print(dated_run_line(datetime.now(UTC), config.archive_timezone, message, elapsed_ms))


def _end_refused(config: Config, verb: str, why: str, started: float) -> None:
    """A run that refused before its work: the `<verb>: refused: ` run summary
    that closes its start line, and its one dated line (review of 71d5aec)."""
    elapsed = _elapsed_since(started)
    _log_run_summary(config, verb, "error", f"refused: {why}", elapsed)
    _print_run_line(config, f"{verb}: refused: {why}", elapsed)


@contextlib.contextmanager
def _crash_logged(config: Config, verb: str, started: float) -> Generator[None]:
    """Close a job's start line when its run dies of a Python error (Gavin,
    2026-10-10): a `<verb>: crashed: <error>` run summary and the dated line,
    then the error goes on exactly as before. A hard kill still leaves only
    the start line, which `ccw doctor` reports once the process is gone."""
    try:
        yield
    except (Exception, KeyboardInterrupt) as exc:
        why = f"crashed: {type(exc).__name__}: {exc}"
        elapsed = _elapsed_since(started)
        if verb == "repair":
            _write_repair_summary(config, RepairCounts(0, 0, 0, 0, 0), elapsed, note=why)
        else:
            _log_run_summary(config, verb, "error", why, elapsed)
        _print_run_line(config, f"{verb}: {why}", elapsed)
        raise


def _log_run_summary(
    config: Config, verb: str, status: str, message: str, elapsed_ms: int | None = None
) -> None:
    """One durable capture.jsonl record per `ccw sweep`/`ccw build`/`ccw archive`
    INVOCATION (ticket 42 #2), not just per failed item.
    Archive joined on 2026-10-10 (W-20261010-A12, Gavin's ruling); before that
    it was kept out to honour its "the source warehouse stays untouched"
    contract, which now allows exactly its start line and this record.

    Before this, a run that captured or rendered anything with zero failures left no
    durable trace at all -- `ccw sweep`'s own launchd stdout redirect is empty by
    design under `--quiet`, and `launchctl print` gives only a lifetime run count with
    no per-run detail. Ticket 41's own incident had to reconstruct "did sweep run
    today" from indirect signals (an uncaptured count dropping, folder mtimes,
    `ccw repair`'s unrelated log) for exactly this reason.

    Same six-field schema and best-effort contract as `_log_build_failure` /
    `_log_repair_outcome` / `_log_companions` just above: new context folds into
    `message` (`f"{verb}: {message}"`), never a new JSON key. Written REGARDLESS of
    `--quiet` (mirrors `_log_repair_outcome`'s own contract): quiet only drops the
    human-readable stdout summary, never the durable record.

    `status` is `ok` or `error`, so a failed run lands in `ccw status`'s "Recent
    errors" the same way any other error record does (status.py's `_recent_errors`
    filters on exactly this field). `reconcile._EXCLUDED_PREFIXES` carries this verb's
    own `f"{verb}: "` prefix, since a run summary names no session and must never be
    misread as one lost session (it is checked against the per-item failure prefixes
    `sweep item `/`build failed: `, which this deliberately does not share, so there is
    no collision either way)."""
    try:
        notify.append_log(
            config,
            {
                "at": datetime.now(UTC).isoformat(),
                "status": status,
                "session": None,
                "project": None,
                "message": f"{verb}: {message}",
                "elapsed_ms": elapsed_ms,
            },
        )
    except Exception:
        return


def _log_sweep_started(config: Config) -> None:
    """One `sweep-started` capture.jsonl record, written BEFORE `ccw sweep` does any
    work (W-20260930-A28), so a sweep killed mid-run leaves a start with no run
    summary after it, which `doctor._sweep_unfinished` reports. Before this, the
    only sweep record was the summary written at the very end, and a killed sweep
    left nothing: the 2026-09-29 12:30 sweep logged items until 12:49 AEST and
    vanished when its launchd job was reloaded at 13:57.

    The message is `sweep started (pid N)`, deliberately NOT the `sweep: ` run
    summary prefix: every reader of that prefix counts one summary per
    invocation (`_last_sweep_completed`, `reconcile._EXCLUDED_PREFIXES`, the
    ticket 42 #2 tests). The pid folds into `message` under the same six-field
    rule as `_log_run_summary`, because the sweep lock is released before the
    sweep-triggered build and the coverage scan, so doctor needs the process
    itself to tell a long tail from a dead run. Best effort, like its siblings."""
    try:
        notify.append_log(
            config,
            {
                "at": datetime.now(UTC).isoformat(),
                "status": "sweep-started",
                "session": None,
                "project": None,
                "message": f"sweep started (pid {os.getpid()})",
                "elapsed_ms": None,
            },
        )
    except Exception:
        return


def _log_job_started(config: Config, verb: str) -> None:
    """One `<verb>-started` capture.jsonl record, written before a scheduled
    job's work (W-20261010-A12), so a run that dies leaves a start with no
    summary after it. Same shape as `_log_sweep_started`; best effort."""
    try:
        notify.append_log(
            config,
            {
                "at": datetime.now(UTC).isoformat(),
                "status": f"{verb}-started",
                "session": None,
                "project": None,
                "message": f"{verb} started (pid {os.getpid()})",
                "elapsed_ms": None,
            },
        )
    except Exception:
        return


def _log_companions(
    config: Config, status: str, short: str | None, message: str, elapsed_ms: int | None
) -> None:
    """One durable capture.jsonl record for the companions child (ticket 37 Part B).

    Same six-field schema and best-effort contract as `_log_build_failure` /
    `_log_repair_outcome` just above (cli.py's own stated invariant: new context
    folds into `message`, never a new JSON key, so nothing that reads
    capture.jsonl today needs to change). `status` carries `companions-started`
    / `companions-done` / `error`; `doctor._companions_stalled` pairs started
    against done by `short` to spot a child that died mid-run, the same
    started/ok pairing ticket 37 Part B row 1 already shipped for
    `ccw-hook.log`.

    The `companions: ` PREFIX ON EVERY MESSAGE, added here rather than at each
    call site (matching `_log_repair_outcome`'s own `f"repair: {message}"`
    shape), is what lets `doctor._companions_stalled` tell a companions-child
    error apart from an unrelated `error` line sharing the same `status` value
    - an `error` record from `_log_stage_failure` or `_log_build_failure` never
    carries this prefix, so a coincidental `session` match between them can
    never be misread as this child having reported in."""
    try:
        notify.append_log(
            config,
            {
                "at": datetime.now(UTC).isoformat(),
                "status": status,
                "session": short,
                "project": None,
                "message": f"companions: {message}",
                "elapsed_ms": elapsed_ms,
            },
        )
    except Exception:
        return


def _log_render_share_away(config: Config, short: str, *, projected: bool) -> None:
    """One `info` capture.jsonl line for a render whose archive mirror waited
    because the share is away (2026-11-28, red-team R2). `append_log` only, so
    no webhook, voice or desktop alert fires; best-effort like its siblings."""
    what = (
        "local projection only"
        if projected
        else "nothing rendered here (keep_projections = false)"
    )
    try:
        notify.append_log(
            config,
            {
                "at": datetime.now(UTC).isoformat(),
                "status": "info",
                "session": short,
                "project": None,
                "message": (
                    f"render: share away, {what}; the next sweep files the archive copy"
                ),
                "elapsed_ms": None,
            },
        )
    except Exception:
        return


def _log_render_done(config: Config, short: str, elapsed_ms: int | None) -> None:
    """One `render-done` capture.jsonl record when a session render finishes
    (W-20260929-A62; ruling: Gavin, 2026-09-29, option 2). The end of the
    pipeline the hook's `ok` line and `_log_companions`'s pair begin:
    `doctor._pipeline_in_flight` reads a re-capture as still rendering until this
    line lands. Same six-field schema and best-effort contract as
    `_log_companions`, and `append_log` only, so no webhook or voice fires."""
    try:
        notify.append_log(
            config,
            {
                "at": datetime.now(UTC).isoformat(),
                "status": "render-done",
                "session": short,
                "project": None,
                "message": "render: rendered",
                "elapsed_ms": elapsed_ms,
            },
        )
    except Exception:
        return


def _run_companions(args: Sequence[str]) -> int:
    """`ccw companions --session s:<key> --transcript PATH`: the detached
    companions child (ticket 37 Part B), spawned by `_spawn_companions` only
    from the `stored` branch of `_report_capture` - so a missing catalog row
    here means something else deleted it in the meantime, not a normal race.

    Re-derives `project_id` and `session_uuid` from the catalog by `short`
    rather than taking them on argv, and calls `capture.archive_companions` -
    the SAME function the hook calls inline when `defer_companions` is false,
    so the detached and inline paths can never drift into two different
    copiers.

    Logs a `companions-started` / `companions-done` pair (see `_log_companions`)
    into the same `logs/capture.jsonl` the hook already writes; O_APPEND makes
    concurrent appends from the hook and this child safe by construction.

    Never raises into anything (it is detached, no stdio, nobody waits on it
    or reads its exit code); mirrors `_run_notify`'s posture rather than the
    render child's (which IS observed, via its own error-notify path).

    THEN IT SPAWNS THE RENDER CHILD, on every way out once it knows the
    session: done, failed, no catalog row, unloadable config (principal ruling
    2026-09-29, "copy, then render"; see `_report_capture`). A render that never
    happens is worse than a render that lists too little (F7), so the only way
    out that skips it is a config that loaded and names no archive, where the
    hook already spawned the render itself. The render child stays a separate
    detached process so its own error-notify path is unchanged. A child killed
    outright (SIGKILL, no `finally` runs) leaves the session to the next
    `ccw repair` or `ccw build`, and `ccw doctor` reports it meanwhile.
    Pinned by tests/test_render_after_companions.py."""
    rest = args[1:]
    session_arg = _flag_value(rest, "session")
    transcript_arg = _flag_value(rest, "transcript")
    if session_arg is None:
        return 0
    short = session_arg[2:] if session_arg.startswith("s:") else session_arg
    config: Config | None = None
    try:
        config = load_config()
        if transcript_arg is None or config.send_only:
            return 0
        return _companions_pass(config, short, Path(transcript_arg))
    except Exception:
        return 0
    finally:
        if config is None or (config.archive_root is not None and not config.send_only):
            _spawn_render(short)
        # Last, and from here rather than the hook, so the hook's time cannot change.
        _spawn_send()


def _companions_pass(config: Config, short: str, transcript_path: Path) -> int:
    """The body of `_run_companions`: look the session up, copy, log the pair."""
    start = time.monotonic()
    try:
        conn = catalog.open_catalog(config.root)
        try:
            row = cast(
                "tuple[object, ...] | None",
                conn.execute(
                    "SELECT project_id, session_uuid FROM session WHERE short = ?", (short,)
                ).fetchone(),
            )
            if row is None:
                _log_companions(config, "error", short, "no catalog row for this short", None)
                return 1
            project_id, session_uuid = cast("tuple[int, str | None]", row)
            _log_companions(config, "companions-started", short, "started", None)
            capture.archive_companions(config, conn, project_id, transcript_path, session_uuid)
        finally:
            conn.close()
    except Exception as exc:
        _log_companions(config, "error", short, f"failed: {exc!r}", None)
        return 1
    elapsed = max(0, int((time.monotonic() - start) * 1000))
    _log_companions(config, "companions-done", short, "archived", elapsed)
    return 0


def _run_build(args: Sequence[str]) -> int:
    """`ccw build`: project the catalog into projections/ (DESIGN sections 1, 6).

    Incremental by default; --rebuild regenerates every file, --include-hidden also
    projects warmup/no-summary sessions. A live locks/build holder makes build refuse
    without projecting anything (R14). Otherwise prints a one-line report and names any
    failed item (R10); exits non-zero when the build was refused or an item failed."""
    rest = args[1:]
    if any(a in ("--since", "--until") or a.startswith(("--since=", "--until=")) for a in rest):
        # REFUSED in DESIGN 15 block 5, recorded rather than deferred: a windowed
        # build either deletes out-of-window projections (R4) or emits an index
        # that silently omits sessions. Refusing loudly is the whole point.
        print(
            "Error: ccw build does not take --since/--until; a windowed build would "
            "either delete out-of-window projections or hide sessions. Use ccw share "
            "or ccw sweep",
            file=sys.stderr,
        )
        return 1
    problem = _value_flag_problem(rest)
    if problem is not None:
        print(f"Error: {problem}", file=sys.stderr)
        return 1
    rebuild = "--rebuild" in rest
    include_hidden = "--include-hidden" in rest
    config = _load(rest)
    started = datetime.now(UTC)
    report = build.build(
        config,
        rebuild=rebuild,
        include_hidden=include_hidden,
        root_guard=archive.RootGuard(config, "build"),
    )
    if any(outcome.action == build.BUILD_LOCK_HELD for outcome in report.outcomes):
        # Ticket 42 #2: see the matching comment in _run_sweep.
        _log_run_summary(config, "build", "error", "refused: lock held by a live holder")
        print("build refused: lock held by a live holder", file=sys.stderr)
        return 2
    built = sum(1 for outcome in report.outcomes if outcome.action == "built")
    unchanged = sum(1 for outcome in report.outcomes if outcome.action == build.UNCHANGED)
    failures = report.failures
    for outcome in failures:
        print(f"build failed: {outcome.item}: {outcome.detail or outcome.action}", file=sys.stderr)
        _log_build_failure(config, outcome, "build")
    # "unchanged" is its own segment, never folded into "built" (R10/F6):
    # an all-skipped run must not read as "0 built" with no explanation,
    # mirroring archive.MigrationReport.summary()'s "N unchanged" line.
    lost, paused = _root_trouble(report, "build")
    sessions = len(report.outcomes) - len(lost) - len(paused)
    summary = (
        f"{sessions} sessions, {built} built, "
        f"{unchanged} unchanged, {len(failures)} failed"
    )
    if paused:
        summary += f", paused {len(paused)} time(s) waiting for the archive root"
    if not lost:
        _note_whole_build(config, started)
    # W-20260929-A58: a head a hook capture superseded mid-run is not a failure,
    # and says so only when it happened, so an ordinary run's line is unchanged.
    superseded = sum(1 for outcome in report.outcomes if outcome.action == build.SUPERSEDED)
    if superseded:
        summary += f", {superseded} superseded during this run"
    # W-20260929-A82: a folder with an unreadable manifest is held for repair,
    # named here and on stderr, never a failure of this run.
    held = [outcome for outcome in report.outcomes if outcome.action == build.HELD]
    if held:
        summary += f", {len(held)} held for repair"
        for outcome in held:
            print(f"build held: {outcome.item}: {outcome.detail}", file=sys.stderr)
    if lost:
        summary += "; stopped: " + "; ".join(o.detail for o in lost)
    _log_run_summary(config, "build", "error" if failures or lost else "ok", summary)
    print(f"build: {summary}")
    return 1 if failures or lost else 0


def _root_trouble(
    report: BatchReport, what: str
) -> tuple[list[ItemOutcome], list[ItemOutcome]]:
    """The one stop and the pauses of a run whose archive root went away; the stop is
    named on stderr (W-20261002-A72, and #1694 for a build by hand and an import)."""
    lost = [o for o in report.outcomes if o.action == archive.ROOT_LOST]
    for outcome in lost:
        print(f"{what} stopped: {outcome.detail}", file=sys.stderr)
    return lost, [o for o in report.outcomes if o.action == archive.ROOT_PAUSED]


def _note_whole_build(config: Config, started: datetime) -> None:
    """Record that every head was built, and checked in full, from `started`, so the next
    sweep does not do it again (#8565). Best effort: unsaid, it builds once too often."""
    if config.archive_root is None:
        return
    try:
        archive.mark_built(config.root, started)
        archive.mark_checked(config.root, started)
    except OSError as exc:
        print(f"build: its record was not written: {exc}", file=sys.stderr)


def _render_flags(rest: Sequence[str]) -> tuple[str | None, str | None, str | None]:
    """Split `ccw render` args into (session_key, out_dir, source_path).

    `--session s:<key>` selects the catalog form; a bare positional selects the ad-hoc
    form; `--out DIR` names the ad-hoc destination. This splits only the SELECTION
    arguments; the Group-A content flags slice 13 added are layered separately through
    load_config(flags=...) (DESIGN section 8), which is why this stayed hand-rolled."""
    session: str | None = None
    out: str | None = None
    source: str | None = None
    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg == "--session":
            session = rest[i + 1] if i + 1 < len(rest) else None
            i += 2
        elif arg.startswith("--session="):
            session = arg[len("--session=") :]
            i += 1
        elif arg == "--out":
            out = rest[i + 1] if i + 1 < len(rest) else None
            i += 2
        elif arg.startswith("--out="):
            out = arg[len("--out=") :]
            i += 1
        else:
            if source is None and not arg.startswith("-"):
                source = arg
            i += 1
    return session, out, source


def _mirror_to_archive(config: Config, label: str, stem: str, data: bytes) -> None:
    """Keep the archive-first tree CURRENT from the capture path (slice 19i).

    Before this, `ccw archive` filled a tree once and nothing kept it there, so
    every new session landed in the old store and the tree drifted from the
    moment the command finished. It was an export, not an archive.

    OPT-IN. No `archive_root` means this is a no-op and the capture path behaves
    exactly as it did before, which is what lets the slice ship against a live
    warehouse.

    NO LONGER SWALLOWS ITS OWN FAILURES (corrected 2026-09-01, ticket 34). It
    used to catch and drop any exception here on the theory that DESIGN 12
    forbids the detached child from turning a STORED capture into a lost one.
    That theory over-reached: this function's only caller, `_render_session`,
    already has its own outer `except Exception` (DESIGN section 4's documented
    contract for this exact call site) that reports a best-effort error
    notification and exits non-zero WITHOUT touching capture or catalog state
    -- the "never lose a stored capture" guarantee was already provided one
    frame up. Swallowing here just hid the failure from it, which is exactly
    the forbidden shape FINDINGS F7 names ("any error on the evidence path
    aborts the action for that item and reports it") and DESIGN section 13
    requires ("item-level errors: report + skip item, never reclassify").
    Confirmed live 2026-08-04: a sweep stored 642 sessions with zero rendered
    pages, invisible until a manual `ccw archive --verify` (cli.py's own
    `_run_sweep` comment records it) -- silence like that is what this swallow
    produced whenever it fired.

    Takes the two fields it needs rather than the catalog head object: the
    head type is private to build.py, and reaching across a module boundary
    for a private name is coupling this function does not need.

    It calls the same folder writer `ccw archive` calls (R9), so a session
    captured live and the same session migrated land in the same folder. A
    second implementation here would silently double the tree.
    """
    if config.archive_root is None:
        return
    archive.write_session_folder(
        config.archive_root,
        label,
        data,
        build.render_options(config),
        config.archive_timezone,
        warehouse_root=config.root,
        fallback_stem=stem,
    )


def _open_rendered_page(config: Config, directory: Path, short: str) -> None:
    """Best-effort `--open`: hand this session's rendered HTML page to the
    platform opener (ticket 28.1). Checks the archive folder first when one is
    configured, mirroring `_reveal_target`'s "the archive is the deliverable"
    precedent, then falls back to the personal projections copy. Needs the
    literal FILE rather than `_reveal_target`'s own answer (a bare directory in
    the no-archive case), so it checks existence itself rather than trusting a
    folder computed for a different call site. With both retired there is
    nothing to open, and this is silently a no-op like every other
    fire-and-forget sink here (DESIGN section 12)."""
    candidates: list[Path] = []
    if config.archive_root is not None:
        candidates.append(Path(_reveal_target(config, short)) / "conversation.html")
    if config.keep_projections:
        candidates.append(directory / "conversation.html")
    for candidate in candidates:
        if candidate.exists():
            try:
                notify.open_page(str(candidate))
            except Exception:
                pass
            return


def _replaced(config: Config, short: str) -> bool:
    """Whether a newer copy has taken this one's place since it was looked up (#1673).
    Says so, as a render of a replaced copy does."""
    conn = catalog.open_catalog(config.root)
    try:
        if build.head_for_short(conn, short, config) is not None:
            return False
        why = build.why_not_head(conn, short, config)
    finally:
        conn.close()
    print(f"nothing written: s:{short} {why}", file=sys.stderr)
    return True


def _render_session(session_key: str, rest: Sequence[str], *, open_flag: bool = False) -> int:
    """`ccw render --session s:<key>`: (re)project one stored session, the hook's
    detached child (DESIGN section 4). Projects only a CURRENT head through the shared
    build helper (build.head_for_short, R9/F8): a short with no catalog row is the
    error contract (exit 1), but a short that exists yet is superseded or hidden is a
    clean no-op (return 0) that lays down no orphan dir the next build would prune.

    As the hook's detached child this is the last surviving signal on failure (DESIGN
    section 4): a render error emits a best-effort error notification (never raising)
    and exits non-zero, and a successful render honors the open-folder opt-in. A
    superseded/hidden no-op is not a failure, so it stays silent.

    A successful render appends a `render-done` line (`_log_render_done`,
    W-20260929-A62), the signal `ccw doctor` waits for on a re-capture."""
    short = session_key[2:] if session_key.startswith("s:") else session_key
    start = time.monotonic()
    config = _load(rest)
    conn = catalog.open_catalog(config.root)
    try:
        exists = (
            conn.execute("SELECT 1 FROM session WHERE short = ?", (short,)).fetchone() is not None
        )
        head = build.head_for_short(conn, short, config) if exists else None
        if exists and head is None:
            # Exit 0 with no word at all once read as a page that had been written (#8579).
            print(f"nothing written: s:{short} {build.why_not_head(conn, short, config)}",
                  file=sys.stderr)
    finally:
        conn.close()
    if not exists:
        print(f"Error: no stored session for s:{short}", file=sys.stderr)
        return 1
    if head is None:  # exists but superseded or hidden: clean no-op, no dir laid down
        return 0
    directory = build.projection_dir(
        config.root / "projections", head.label, head.first_ts, head.slug, head.short
    )
    share_away = False
    try:
        # Ticket 44a: the mirror below writes into the archive, so an unproven
        # root is refused here, before anything is written, and reported through
        # the same error path as any other render failure.
        #
        # ONE EXCEPTION, 2026-11-28 (red-team R2): a sweep-only share that is
        # simply not mounted (`doctor.is_share_away`: the vault holds the
        # session, the root is absent or an empty mount point). That is every
        # session end on such a machine, not a failure, so the local projection
        # is still written, the archive mirror is skipped (the next sweep's
        # build files it), one info line is logged, and no error is notified.
        if config.archive_root is not None:
            try:
                archive.require_root(
                    config.archive_root, config.archive_timezone, warehouse_root=config.root
                )
            except archive.ArchiveRootRefused:
                if not doctor.is_share_away(config):
                    raise
                share_away = True
        try:
            data = archive.read_payload(
                config,
                label=head.label,
                first_ts=head.first_ts,
                session_uuid=head.session_uuid,
                short=head.short,
                sha256=head.hash,
            )
        except Exception:
            # With no vault, a copy replaced since the lookup cannot be read at all.
            if _replaced(config, short):
                return 0
            raise
        if _replaced(config, short):
            return 0
        if config.keep_projections:
            build.write_projection(directory, data, build.render_options(config), force=False)
        if not share_away:
            _mirror_to_archive(
                config, head.label, build.session_stem(head.session_uuid, head.short), data
            )
    except archive.ManifestUnreadable as exc:
        # Held for `ccw repair`, as in build, sweep and `archive --to` (W-20260929-A82):
        # in its ledger, no alert, and no `render-done`, since nothing was drawn (#1650).
        archive.record_hold(config.root, exc.directory, str(exc))
        print(f"held for repair: s:{short}: {exc}", file=sys.stderr)
        return 0
    except Exception as exc:  # the detached child's only surviving signal (DESIGN 4)
        try:
            notify.report(config, notify.NotifyEvent("error", short, None, repr(exc), None))
        except Exception:
            pass
        return 1
    if share_away:
        _log_render_share_away(config, head.short, projected=config.keep_projections)
        if not config.keep_projections:
            # Nothing was rendered anywhere, so no `render-done`: doctor reads
            # that line as "this capture's pipeline finished" (review, 28 Nov).
            return 0
    _log_render_done(config, head.short, max(0, int((time.monotonic() - start) * 1000)))
    if config.open_folder:
        try:
            # NOT `directory`, which is the PROJECTIONS dir: with
            # keep_projections = false it is never written, so the reveal opened
            # nothing. Same defect as the skip branch and found the same day -
            # there are exactly two open_folder call sites and both had it.
            notify.open_folder(config, _reveal_target(config, head.short))
        except Exception:
            pass
    if open_flag:
        _open_rendered_page(config, directory, head.short)
    return 0


def _render_options(rest: Sequence[str]) -> RenderOptions:
    """Ad-hoc render honors the personal render config + content flags when a
    warehouse is configured, and falls back to defaults otherwise; it never opens
    the catalog or the store."""
    try:
        return build.render_options(_load(rest))
    except Exception:
        return RenderOptions()


def _out_under_warehouse(out: str) -> bool:
    """True when an ad-hoc --out resolves inside the warehouse store, projections or
    the archive.

    Guarded only when a warehouse root is configured; with none configured there is
    nothing to protect and the caller renders freely. The target and each guarded root
    are resolved before the ancestor check, so a symlinked or relative --out cannot slip
    an ad-hoc render's write into objects/ or projections/ and clobber the store (F9).
    `archive_root` joined the list (W-20260929-A103): a render into an archive folder
    overwrote its manifest with a bare one and dropped the folder's evidence, and
    `ccw share --out` shares this guard, so it is closed there too."""
    try:
        config = load_config()
    except Exception:
        return False
    target = Path(out).resolve()
    guarded_roots = [config.root / "objects", config.root / "projections"]
    if config.archive_root is not None:
        guarded_roots.append(config.archive_root)
    if config.ask_view is not None:
        guarded_roots.append(config.ask_view)
    for guarded in guarded_roots:
        anchor = guarded.resolve()
        if target == anchor or anchor in target.parents:
            return True
    return False


def _render_adhoc(
    source: str, out: str | None, rest: Sequence[str], *, open_flag: bool = False
) -> int:
    """`ccw render <path> [--out DIR]`: render a transcript outside the store to a
    directory, without touching the catalog (DESIGN section 7). With no --out the target
    is a fresh temp dir (outside projections) whose path is printed. A user --out is
    rejected when it resolves inside the warehouse store or projections, so an ad-hoc
    render cannot clobber them (F9). A missing or unreadable source is the CLI error
    contract: `Error: <msg>` on stderr, exit 1."""
    try:
        data = Path(source).read_bytes()
    except OSError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if out is not None and _out_under_warehouse(out):
        print(
            "Error: --out must not be inside the warehouse store, projections or archive",
            file=sys.stderr,
        )
        return 1
    directory = Path(out) if out is not None else Path(tempfile.mkdtemp(prefix="ccw-render-"))
    build.write_projection(directory, data, _render_options(rest), force=False)
    if out is None:
        print(str(directory))
    if open_flag:
        try:
            notify.open_page(str(directory / "conversation.html"))
        except Exception:
            pass
    return 0


def _open_from_afar(config: Config, session: str) -> int:
    """`ccw render --session s:<key> --open` with `[ask]` (#11540): the server says which
    session it is, the read-only view holds it, and the page is made here, in a new
    folder whose path is printed. Nothing is written to an archive. Without `--open` the
    verb rebuilds this machine's own files, as the capture hook's child needs."""
    places = afar.find_or_say(config, "render", [session], {})
    if isinstance(places, int):
        return places
    for key, why in places.absent:
        short = key.removeprefix("s:")
        if why is None:
            print(f"Error: no stored session for s:{short}", file=sys.stderr)
            return 1
        print(f"nothing written: s:{short} {why}", file=sys.stderr)
        return 0
    try:
        data = places.read(places.sessions[0])
    except OSError as exc:
        print(f"Error: the session could not be read: {exc}", file=sys.stderr)
        return 1
    directory = Path(tempfile.mkdtemp(prefix="ccw-page-"))
    build.write_projection(directory, data, build.render_options(config), force=False)
    print(str(directory))
    try:
        notify.open_page(str(directory / "conversation.html"))
    except Exception:
        pass
    return 0


def _run_render(args: Sequence[str]) -> int:
    """`ccw render`: dispatch the --session (catalog) and ad-hoc (path) forms."""
    rest = args[1:]
    problem = _value_flag_problem(rest)
    if problem is not None:
        print(f"Error: {problem}", file=sys.stderr)
        return 1
    session, out, source = _render_flags(rest)
    open_flag = "--open" in rest
    if session is not None and open_flag:
        config = _load(rest)
        if _asks(config):
            return _open_from_afar(config, session)
    if session is not None:
        return _render_session(session, rest, open_flag=open_flag)
    if source is not None:
        return _render_adhoc(source, out, rest, open_flag=open_flag)
    print("Error: render requires --session s:<key> or a transcript path", file=sys.stderr)
    return 1


_PROJECT_SUBCOMMANDS = "list | show <id> | rename <id> <label> | move OLD NEW | merge A B"


def _project_id_arg(raw: str) -> int | None:
    try:
        return int(raw)
    except ValueError:
        print(f"Error: project id must be an integer, got {raw!r}", file=sys.stderr)
        return None


def _run_project(args: Sequence[str]) -> int:
    """`ccw project` (DESIGN section 7): list / show / rename / move / merge.

    Completed at the v1 exit review 2026-07-24, which found DESIGN section 7 specifying
    all five while only `rename` existed. `show` is the load-bearing one: DESIGN section 8
    keys per-project config on `[project.<registry-id>]` and names this command as the way
    to obtain that id, so the per-project override feature had no documented way to be
    used. `list` and `show` read the catalog ONLY and open no stored payload (R6/F5).

    Every registry edit goes through the registry module rather than SQL written here (R9),
    so `move` and `merge` inherit its validation: a move whose old path is unclaimed or
    whose new path belongs to another project RAISES rather than silently recording
    nothing, and a merge validates both ids and soft-retires (R4: rows are never removed).
    Paths are time-stamped alias CLAIMS and claims are append-only, so a move ADDS the new
    path and keeps the old one (DESIGN section 2).
    """
    rest = args[1:]
    if not rest:
        print(f"Error: project requires a subcommand ({_PROJECT_SUBCOMMANDS})", file=sys.stderr)
        return 1
    sub, operands = rest[0], rest[1:]
    if sub not in ("list", "show", "rename", "move", "merge"):
        print(
            f"Error: unknown project subcommand {sub!r} ({_PROJECT_SUBCOMMANDS})",
            file=sys.stderr,
        )
        return 1

    config = load_config()
    if config.send_only:
        print(
            "note: this machine only sends, so its own list is old; the server has the new one",
            file=sys.stderr,
        )
    conn = catalog.open_catalog(config.root)
    try:
        if sub == "list":
            rows = conn.execute("SELECT id, label, retired FROM project ORDER BY id").fetchall()
            if not rows:
                print("no projects yet")
                return 0
            for project_id, label, retired in rows:
                # A retired project is SHOWN and marked, never hidden: rows are
                # soft-flagged (R4), so the command that enumerates projects must not
                # make a merged one appear to have been deleted.
                mark = "  (retired)" if retired else ""
                print(f"{project_id}\t{label}{mark}")
            return 0

        if sub == "show":
            if not operands:
                print("Error: project show requires <id>", file=sys.stderr)
                return 1
            project_id = _project_id_arg(operands[0])
            if project_id is None:
                return 1
            row = conn.execute(
                "SELECT label, created_at, retired FROM project WHERE id = ?", (project_id,)
            ).fetchone()
            if row is None:
                print(f"Error: no project with id {project_id}", file=sys.stderr)
                return 1
            label, created_at, retired = row
            sessions = conn.execute(
                "SELECT COUNT(*) FROM session WHERE project_id = ?", (project_id,)
            ).fetchone()[0]
            print(f"id: {project_id}")  # DESIGN 8: the id per-project config is keyed by
            print(f"label: {label}")
            print(f"created: {created_at}")
            print(f"retired: {'yes' if retired else 'no'}")
            print(f"sessions: {sessions}")
            print(f"config section: [project.{project_id}]")
            claims = conn.execute(
                "SELECT kind, path, first_seen, last_seen FROM project_alias"
                " WHERE project_id = ? ORDER BY kind, path",
                (project_id,),
            ).fetchall()
            print("claims:" if claims else "claims: (none)")
            for kind, path, first_seen, last_seen in claims:
                print(f"  {kind}\t{path}\t{first_seen} .. {last_seen}")
            return 0

        if sub == "rename":
            if len(operands) < 2:
                print("Error: project rename requires <id> <label>", file=sys.stderr)
                return 1
            project_id = _project_id_arg(operands[0])
            if project_id is None:
                return 1
            label = operands[1]
            if not label.strip():
                print("Error: project rename requires a non-empty label", file=sys.stderr)
                return 1
            exists = (
                conn.execute("SELECT 1 FROM project WHERE id = ?", (project_id,)).fetchone()
                is not None
            )
            if not exists:  # renaming a project that does not exist is an error, not a no-op
                print(f"Error: no project with id {project_id}", file=sys.stderr)
                return 1
            registry.rename_project(conn, project_id, label)
            return 0

        if sub == "move":
            if len(operands) < 2:
                print("Error: project move requires OLD NEW", file=sys.stderr)
                return 1
            old_path, new_path = operands[0], operands[1]
            owner = registry.project_for_path(conn, old_path, "cwd")
            if owner is None:
                print(f"Error: no project claims {old_path}", file=sys.stderr)
                return 1
            try:
                registry.move_project(
                    conn, owner, old_path, new_path, datetime.now(UTC).isoformat()
                )
            except ValueError as exc:  # another project's claim, or a stale old path (R5)
                print(f"Error: {exc}", file=sys.stderr)
                return 1
            print(f"project {owner}: claimed {new_path} (previous claims kept)")
            return 0

        # merge A B: A is KEPT, B is merged into it and soft-retired.
        if len(operands) < 2:
            print("Error: project merge requires A B (A is kept)", file=sys.stderr)
            return 1
        keep_id, merge_id = _project_id_arg(operands[0]), _project_id_arg(operands[1])
        if keep_id is None or merge_id is None:
            return 1
        labels = {
            cast(int, r[0]): cast(str, r[1])
            for r in conn.execute("SELECT id, label FROM project").fetchall()
        }
        try:
            registry.merge_projects(conn, keep_id, merge_id)
        except ValueError as exc:  # same id, unknown id, or a retired keep (R5)
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        keep_label = labels.get(keep_id, str(keep_id))
        merge_label = labels.get(merge_id, str(merge_id))
        # Say which way it went: `merge A B` read cold does not tell you which survives.
        print(
            f"merged {merge_label} ({merge_id}) into {keep_label} ({keep_id});"
            f" {merge_label} is retired, not deleted"
        )
        return 0
    finally:
        conn.close()


def _consented(assume_yes: bool, prompt: str) -> bool:
    """Gate an apply-class external-world write behind an explicit yes (R13/F10).

    --yes is consent. Otherwise a real interactive terminal is prompted once for [y/N].
    A non-TTY stdin (a pipe, a here-string, a cron job) is NOT consent: it returns False
    so the caller aborts having changed nothing (F10). An unreadable stdin also refuses.
    One implementation shared by every apply-class verb (R9)."""
    if assume_yes:
        return True
    if not sys.stdin.isatty():
        return False
    print(prompt, end="", file=sys.stderr)
    try:
        answer = sys.stdin.readline()
    except (OSError, EOFError):
        return False
    return answer.strip().lower() in ("y", "yes")


def _retire_consented(assume_yes: bool) -> bool:
    return _consented(assume_yes, "Rename the source root to _RETIRED_...? [y/N] ")


def _run_migrate(args: Sequence[str]) -> int:
    """`ccw migrate <old-root>`: import a legacy archive through the shared capture
    routine (DESIGN section 10). Plain migrate imports only; `--retire` is a SEPARATE
    explicit step that renames the source root and does NOT import.

    A missing source is a usage error (exit 2); a source that is not a directory is
    refused conservatively (exit 2, R5). `--retire` is gated behind an explicit yes
    (--yes or an interactive prompt); a non-TTY stdin without --yes aborts having
    changed nothing (R13/F10). A plain migrate prints a one-line report, names any
    failed item on stderr (R10), and exits non-zero when any item failed."""
    rest = args[1:]
    retire = "--retire" in rest
    assume_yes = "--yes" in rest
    src_str = next((arg for arg in rest if not arg.startswith("-")), None)
    if src_str is None:
        print("Error: migrate requires <old-root>", file=sys.stderr)
        return 2
    src = Path(src_str)
    if not src.is_dir():
        print(f"Error: migrate source is not a directory: {src}", file=sys.stderr)
        return 2
    if retire:
        if not _retire_consented(assume_yes):
            print("migrate --retire aborted: no consent (use --yes)", file=sys.stderr)
            return 2
        try:
            new_path = migrate.retire(src, year_month=datetime.now(UTC).strftime("%Y-%m"))
        except OSError as exc:  # existing target or a failed rename: report, do not crash (R5)
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        print(str(new_path))
        return 0
    config = load_config()
    report = migrate.migrate(config, src)
    if any(outcome.action == migrate.LOCK_HELD_ACTION for outcome in report.outcomes):
        print("migrate refused: lock held by a live holder", file=sys.stderr)
        return 2
    failures = report.failures
    for outcome in failures:
        print(
            f"migrate failed: {outcome.item}: {outcome.detail or outcome.action}",
            file=sys.stderr,
        )
    stored = sum(1 for outcome in report.outcomes if outcome.action == "stored")
    print(f"migrate: {len(report.outcomes)} items, {stored} stored, {len(failures)} failed")
    return 1 if failures else 0


def _run_import(args: Sequence[str]) -> int:
    """`ccw import --from DIR`: adopt a foreign transcript tree (ticket 25.4).

    Everything is validated UP FRONT and refused as a usage error before any work
    begins: a missing or non-directory `--from` exits 2 having done nothing (R5).

    The end report distinguishes four non-failure outcomes that a single count
    would hide, because each answers a different question the operator will ask:
    what was STORED, what was already here, what branch was PRUNED, and what was
    kept but is not a session. Only `error` items make the exit code non-zero
    (R10); a pruned quarantine is a correct outcome, not a fault.

    `--dry-run` routes to `import_tree.plan`, which takes no lock and opens the
    catalog read-only, so a rehearsal on a warehouse that does not exist yet
    leaves it that way. That property is proved by snapshot in the oracle tests,
    not asserted here: exit 0 plus output is not evidence that nothing happened.
    """
    rest = args[1:]
    source_raw = _flag_value(rest, "from")
    if source_raw is None:
        print("Error: import requires --from DIR", file=sys.stderr)
        return 2
    source = Path(source_raw).expanduser()
    if not source.is_dir():
        print(f"Error: import source is not a directory: {source}", file=sys.stderr)
        return 2
    quiet = "--quiet" in rest
    config = _load(args)

    if "--dry-run" in rest:
        planned = import_tree.plan(config, source)
        failures = planned.failures
        for outcome in failures:
            print(
                f"import failed: {outcome.item}: {outcome.detail or outcome.action}",
                file=sys.stderr,
            )
        if not quiet:
            for outcome in planned.outcomes:
                if outcome.action.startswith("would-"):
                    print(f"  {outcome.action}: {outcome.item}")
            for outcome in planned.outcomes:
                if outcome.action == import_tree.SKIPPED_BRANCH_ACTION:
                    print(f"  pruned: {outcome.item}")
            would_store = sum(1 for o in planned.outcomes if o.action == "would-store")
            print(
                f"import --dry-run: {len(planned.outcomes)} items, "
                f"{would_store} would be stored, 0 written"
            )
        return 1 if failures else 0

    report = import_tree.import_tree(config, source)
    if any(outcome.action == import_tree.LOCK_HELD_ACTION for outcome in report.outcomes):
        print("import refused: lock held by a live holder", file=sys.stderr)
        return 2
    failures = report.failures
    for outcome in failures:
        print(f"import failed: {outcome.item}: {outcome.detail or outcome.action}", file=sys.stderr)
    lost, paused = _root_trouble(report, "import")

    def _count(action: str) -> int:
        return sum(1 for outcome in report.outcomes if outcome.action == action)

    stored = _count("stored")
    pruned = [o for o in report.outcomes if o.action == import_tree.SKIPPED_BRANCH_ACTION]
    kept = _count(import_tree.NOT_A_SESSION_ACTION)
    subagents = _count(import_tree.SUBAGENT_ACTION)
    if not quiet:
        for outcome in pruned:
            print(f"  pruned branch: {outcome.item}")
        for outcome in report.outcomes:
            if outcome.action == import_tree.NOT_A_SESSION_ACTION:
                print(f"  not a session, kept: {outcome.item} -> {outcome.detail}")
            elif outcome.action == import_tree.SUBAGENT_ACTION:
                print(f"  sub-agent, refused: {outcome.item}")
        print(
            f"import: {len(report.outcomes) - len(lost) - len(paused)} items, {stored} stored, "
            f"{len(pruned)} skipped branch, {kept} kept as not a session, "
            f"{subagents} sub-agents refused, {len(failures)} failed"
        )
    # PROJECT WHAT WE JUST STORED, for the reason sweep does (2026-08-04): a
    # stored-but-unrendered session inverts the archive-first premise, and
    # `ccw archive --verify` reported 3,194 problems the one time it happened.
    if stored and not lost:
        started = datetime.now(UTC)
        build_report = build.build(
            config, root_guard=archive.RootGuard(config, "import-triggered build")
        )
        for outcome in build_report.failures:
            print(f"import: projection failed: {outcome.item}: {outcome.detail}", file=sys.stderr)
        lost, _paused = _root_trouble(build_report, "import: projection")
        locked = any(o.action == build.BUILD_LOCK_HELD for o in build_report.outcomes)
        if not lost and not locked:
            _note_whole_build(config, started)
        if build_report.failures:
            return 1
    if stored and lost:
        # As a stopped sweep does: the next one builds what has no pages yet (#1696).
        archive.mark_owed(config.root, datetime.now(UTC))
    return 1 if failures or lost else 0


def _run_status() -> int:
    """`ccw status`: asked of the server when `[ask]` names one (#11540)."""
    config = load_config()
    return ask.show(config, "status") if _asks(config) else _status_here(config)


def _status_here(config: Config) -> int:
    """`ccw status`: recent captures, counts, store size, last errors (DESIGN section 7).

    A pure read surface: it prints status.status_text, which reads the catalog only and
    opens no stored payload under objects/ (R6/F5). Always exits 0; this verb reports the
    warehouse, it does not judge it."""
    print(status.status_text(config))
    return 0


def _run_doctor() -> int:
    """`ccw doctor`: is capture working, and if not since when (DESIGN section 7).

    The one verb that JUDGES rather than reports, which is why it is separate
    from `status`: status answers what is in the warehouse, doctor answers
    whether the machinery works, and conflating them is what let capture sit
    broken for ten days while status looked entirely normal.

    Exits non-zero when capture is not working, so it composes into a cron job
    and a session-start check. Read-only by construction: it opens the catalog
    read-only and never creates the warehouse, because it runs precisely when
    things are already wrong."""
    report = doctor.diagnose(load_config())
    print(doctor.report_text(report))
    return 0 if report.ok else 1


def _run_verify() -> int:
    """`ccw verify`: re-hash objects against their names and cross-check the catalog.

    status.verify wraps store.verify_walk (the one hashing implementation, R9/F8) and
    reports corrupted objects, orphan objects (left in place, R4), and catalog rows whose
    object is missing. Each finding is named by its short hash on stderr so the digest is
    visible in the output; the verb exits non-zero when the store has any finding and 0
    when it is intact and cross-consistent. verify writes and removes nothing (R4)."""
    config = load_config()
    if not config.keep_objects and config.archive_root is not None:
        # Ruling (b), 2026-08-02: `ccw verify` BECOMES archive integrity. It
        # follows the DATA, not a name. Re-hashing a retired vault and reporting
        # "store intact" would be the most dangerous kind of green: a passing
        # check on the one tree that no longer holds anything.
        return _archive_verify(config.archive_root, config.archive_timezone)
    report = status.verify(config)
    findings = report.outcomes
    for outcome in findings:
        print(f"verify: {outcome.action} {outcome.item}: {outcome.detail}", file=sys.stderr)
    if not findings:
        print("verify: store intact and cross-consistent")
    return 1 if findings else 0


def _run_reconcile() -> int:
    """`ccw reconcile`: list sessions on record as permanently unrecoverable (ticket
    42 #5) -- a logged capture error whose session is missing from the source tree,
    the archive, AND the catalog, all three.

    Read-only: the cross-check itself never writes; only `ccw repair`'s daily run
    turns a finding into a dedup record and an alert. Prints the FULL history (no
    window), unlike repair's alert -- an operator investigating a notification wants
    to see everything on record, not just what is recent enough to have re-alerted."""
    config = load_config()
    findings = reconcile.find_unrecoverable(config)
    if not findings:
        print("reconcile: 0 session(s) on record as unrecoverable")
        return 0
    print(f"reconcile: {len(findings)} session(s) on record as unrecoverable")
    for finding in findings:
        print(f"  {finding.at}  {finding.session_uuid}  {finding.message}")
    return 1


def _announce_unrecoverable(config: Config, findings: Sequence[reconcile.Finding]) -> None:
    """New (not already-dedup'd) unrecoverable findings: one durable record per
    session, plus ONE combined desktop+voice alert for the whole batch.

    ONE ALERT, NEVER ONE PER CASE: measured live, a first run finds 14 in the
    default window -- 14 desktop banners would be exactly the ticket 24.7 trap (a
    banner nobody reads). THE DEDUP IS THE LOG COMPARE, not a timer
    (capture._note_unknown_siblings states the same principle for its own anomaly):
    a session already announced stays silent on every later run until it ages out
    of the window, and a genuinely NEW error for the same session re-fires --
    correct, because that is a new failure. Every sink is best-effort (DESIGN 12)."""
    if not findings:
        return
    now_iso = datetime.now(UTC).isoformat()
    for finding in findings:
        try:
            notify.append_log(
                config,
                {
                    "at": now_iso,
                    "status": "unrecoverable",
                    "session": None,
                    "project": None,
                    "message": f"confirmed unrecoverable: {finding.message}",
                    "elapsed_ms": None,
                    "session_uuid": finding.session_uuid,
                },
            )
        except Exception:  # noqa: BLE001 - a signal never fails repair (DESIGN 12)
            continue
    oldest = min(findings, key=lambda f: f.at)
    plural = "s are" if len(findings) != 1 else " is"
    sentence = (
        f"cc-warehouse: {len(findings)} session{plural} permanently unrecoverable."
        f" Their transcripts vanished before capture. Oldest is {oldest.at[:10]}."
    )
    try:
        notify.alert(config, "cc-warehouse", sentence)
        notify.speak(config, sentence)
    except Exception:  # noqa: BLE001 - a signal never fails repair (DESIGN 12)
        return


def _retract_unrecoverable(config: Config, findings: Sequence[reconcile.Finding]) -> None:
    """One `unrecoverable-retracted` record per recorded session the empty-session
    ruling now calls empty (W-20260929-A61; ruling: Gavin, 2026-09-29, option b).

    The same keys as the unrecoverable record it cancels, so capture.jsonl gains no
    new field; the reason folds into `message`. Append-only: the record it cancels
    stays in the file. NO ALERT: a retraction is good news, and a banner nobody
    needs is the ticket 24.7 trap (tests/test_reconcile.py::
    test_a_retraction_raises_no_alert). Best-effort like every sink (DESIGN 12)."""
    now_iso = datetime.now(UTC).isoformat()
    for finding in findings:
        try:
            notify.append_log(
                config,
                {
                    "at": now_iso,
                    "status": reconcile.RETRACTED,
                    "session": None,
                    "project": None,
                    "message": (
                        "retracted unrecoverable: the session said nothing"
                        f" (only /quit or /exit, or no input with a session-env dir);"
                        f" error was: {finding.message}"
                    ),
                    "elapsed_ms": None,
                    "session_uuid": finding.session_uuid,
                },
            )
        except Exception:  # noqa: BLE001 - a signal never fails repair (DESIGN 12)
            continue


def _announce_refusals(config: Config, refusals: Sequence[tuple[str, str, str]]) -> None:
    """(session_uuid, folder name, message) for each folder repair left untouched
    this run (W-20260929-A82). One `repair-refused` record per folder whose
    (session_uuid, message) is NEW, plus ONE combined desktop+voice alert for the
    new ones. A folder already announced with the same problems stays silent, so
    a daily job never nags (the ticket 24.7 trap); `_log_repair_outcome` still
    records every run. Same shape and best-effort contract (DESIGN 12) as
    `_announce_unrecoverable`."""
    known = reconcile.known_refusals(config)
    new = [r for r in refusals if (r[0], r[2]) not in known]
    if not new:
        return
    now_iso = datetime.now(UTC).isoformat()
    for session_uuid, _name, message in new:
        try:
            notify.append_log(
                config,
                {
                    "at": now_iso,
                    "status": reconcile.REPAIR_REFUSED,
                    "session": None,
                    "project": None,
                    "message": message,
                    "elapsed_ms": None,
                    "session_uuid": session_uuid,
                },
            )
        except Exception:  # noqa: BLE001 - a signal never fails repair (DESIGN 12)
            continue
    first = new[0]
    plural = "s" if len(new) != 1 else ""
    sentence = (
        f"cc-warehouse: repair left {len(new)} archive folder{plural} untouched because a"
        f" file changed and ccw cannot explain it. First: {first[1]}."
    )
    try:
        notify.alert(config, "cc-warehouse", sentence)
        notify.speak(config, sentence)
    except Exception:  # noqa: BLE001 - a signal never fails repair (DESIGN 12)
        return


def _render_quietly(short: str) -> "subprocess.CompletedProcess[str]":
    """Draw one saved session's pages in a child, as the hook does, and wait for it.

    For unattended, scheduled runs, never a human ending a real session, so the
    open-folder reveal is forced off whatever config.toml says (see `_run_repair`)."""
    env = {**os.environ, "CCW_OPEN_FOLDER": "0"}
    return subprocess.run(
        [sys.executable, "-m", "cc_warehouse", "render", "--session", f"s:{short}"],
        capture_output=True,
        text=True,
        env=env,
    )


# Its own lock: two runs never save the same session, and the nightly sweep never waits.
_ENDED_LOCK = "ended"


def _run_sweep_ended(args: Sequence[str]) -> int:
    """`ccw sweep --ended`: save what a closed tab left behind, with its pages (#12822).

    The nightly sweep stays the net under it: this reads no file it does not save, builds
    nothing else, and gives way to a running sweep, whose lock it never takes, so it can
    never make the nightly one skip. Its lines start with `ended:`, never `sweep:`, which
    `ccw doctor` reads as the nightly run's own."""
    others = [a for a in args if a not in ("sweep", "--ended", "--quiet", "--dry-run")]
    if others:
        print(
            f"Error: sweep --ended takes only --dry-run and --quiet, not {others[0]}",
            file=sys.stderr,
        )
        return 1
    config = load_config()
    sources = [Path.home() / ".claude" / "projects", *config.extra_sources]
    refused = archive.root_refusal(config)
    if refused is not None:
        for outcome in refused.outcomes:
            print(f"ended: refused: {outcome.detail}", file=sys.stderr)
        return 1
    if "--dry-run" in args:
        paths = ended.waiting(config, sources)
        for path in paths:
            print(f"  would-store: {path}")
        print(f"ended --dry-run: {len(paths)} session(s) would be saved, 0 written")
        return 0
    if store.lock_is_held(config.root, "sweep") or not store.acquire_lock(
        config.root, _ENDED_LOCK
    ):
        print("ended: skipped: a sweep is running")
        return 0
    started = time.monotonic()
    saved = 0
    failures: list[str] = []
    try:
        guard = archive.RootGuard(config, "ended")
        paths = ended.waiting(config, sources)
        for index, path in enumerate(paths):
            try:
                failure = guard.run(path.name, functools.partial(_save_ended, config, path), bool)
            except archive.RootLost:
                failures.append(guard.lost_outcome(len(paths) - index).detail)
                break
            if failure:
                failures.append(f"{path.name}: {failure}")
            else:
                saved += 1
    finally:
        store.release_lock(config.root, _ENDED_LOCK)
    for failure in failures:
        print(f"ended: failed: {failure}", file=sys.stderr)
    summary = f"{saved} saved, {len(failures)} failed"
    elapsed = _elapsed_since(started)
    if saved or failures:
        _log_run_summary(config, "ended", "error" if failures else "ok", summary, elapsed)
    _print_run_line(config, f"ended: {summary}", elapsed)
    return 1 if failures else 0


def _save_ended(config: Config, path: Path) -> str:
    """Save one session as its hook would have, then draw its pages; "" or what failed.

    The pages at once, not at the next build: `ccw doctor` samples the newest folders and
    calls one with no pages broken, so 112 saved without them warned at every session start."""
    try:
        result = capture.capture_transcript(config, path, session_id=None, cwd=None)
    except Exception as exc:  # noqa: BLE001 - R10: name it and carry on
        return f"{type(exc).__name__}: {exc}"
    if result.action == "error":
        return result.detail
    if result.action != "stored":
        return ""
    render = _render_quietly(result.short)
    if render.returncode != 0:
        return f"saved, but its pages failed: {render.stderr.strip() or render.returncode}"
    return ""


def _run_repair(rest: Sequence[str]) -> int:
    """`ccw repair`: re-render any of the same recent archive folders `ccw doctor`'s
    desync check flags (ticket 32 -- a real 2026-08-23 incident: the hook's detached
    render child never finished, leaving a folder's JSONL archived with none of its
    five generated files, invisible until a human noticed doctor's RED banner and
    fixed it by hand).

    A separate, explicit, WRITING verb -- doctor stays read-only by construction (its
    own module docstring), so this exists precisely so doctor's output, a public
    compatibility surface an external tool (ccw-watch) parses, never gains a silent
    write side effect.

    Resolves each broken folder's session_uuid (from its own name, R12) to a catalog
    short, then calls the SAME render path the hook's detached child uses (`ccw render
    --session s:<key>`), synchronously -- repair is an explicit operator/scheduled
    action, not a hook, so waiting on it is fine. Never touches a folder outside
    doctor's own bounded recent sample (R9: one instrument, shared).

    `CCW_OPEN_FOLDER` is forced off in that child's environment regardless of what
    config.toml says (found 2026-09-10 by reading the code, not yet observed live).
    `open_folder` is one config switch shared with the hook's own detached render
    child, which DOES want the reveal -- a human just ended a real session by hand.
    This job runs unattended, on a schedule; without the override it would inherit
    that same switch and pop a Finder window open every time it fixed something,
    with nobody there to want or dismiss it.

    `--quiet` matches `sweep`'s own contract exactly (cli.py `_run_sweep`): drops the
    STDOUT summary lines, keeping only the one dated run line (W-20261010-A12, Gavin
    2026-10-10), so a scheduled run's log gains one line per run -- failures still go
    to stderr and the exit code is unaffected.

    Ticket 42 #5: ALSO runs the reconciliation cross-check and announces any NEWLY
    confirmed unrecoverable session, deliberately BEFORE the desync early-return just
    below -- a healthy machine with nothing to re-render is the NORMAL daily case, and
    a check placed after that return would never run on exactly the machines where it
    matters. This does not change repair's own return contract: the exit code still
    reflects desync-repair success/failure only; the reconciliation alert is a
    separate, always-best-effort signal (desktop + voice), not a repair failure.

    W-20260929-A61: the same pass then RETRACTS any already-recorded session the
    empty-session ruling now calls empty (`_retract_unrecoverable`), sharing one
    history.jsonl read with the new-loss check and raising no alert.

    W-20260929-A82 (ruling: Gavin, 2026-09-29): repair re-renders ONLY what ccw
    itself explains (`doctor.unexplained`). A re-render rewrites the manifest from
    the files on disk, so rendering over any other mismatch recorded the changed
    bytes as the new truth, logged "fixed", and left every later check clean.
    Such a folder is first RESTORED from ~/.claude when a source file hashes to
    the manifest's kept record (`archive.restore_from_sources`); otherwise it is
    HELD: left untouched (whole, even with missing pages), announced once per
    distinct problem set (`_announce_refusals`), and re-checked on every run until
    it verifies clean, in or out of the 25-folder sample. While a batch lock is
    held, a mismatch on a file written after that lock was taken, and after its
    manifest, is the batch's own write and is PENDING instead
    (`doctor.pending_under_lock`): no render, no refusal, no alert, one `pending`
    log line.

    EXIT CODE (send-back item 6): 1 only when repair ITSELF failed. A held folder
    exits 0 and is counted in the one `repair-summary` line each run writes
    (`_write_repair_summary`), which the start-up hook reads on its own clock
    (tests/test_repair_refuses_unexplained.py, tests/test_repair_sendback.py)."""
    quiet = "--quiet" in rest
    config = _load(rest)
    started = time.monotonic()
    _log_job_started(config, "repair")
    with _crash_logged(config, "repair", started):
        return _repair_body(config, quiet, started)


def _repair_body(config: Config, quiet: bool, started: float) -> int:
    """`ccw repair`'s run after its start line (see `_run_repair`)."""
    # Ticket 44a: repair re-renders INTO the archive, so an unproven root is
    # refused before any work, named on stderr and logged like any repair failure.
    if config.archive_root is not None:
        try:
            archive.require_root(
                config.archive_root, config.archive_timezone, warehouse_root=config.root
            )
        except archive.ArchiveRootRefused as exc:
            _log_repair_outcome(config, "error", None, str(exc))
            print(f"repair: {exc}", file=sys.stderr)
            elapsed = _elapsed_since(started)
            _open, summary = _write_repair_summary(
                config, RepairCounts(0, 0, 0, 0, 0), elapsed, note=f"refused: {exc}"
            )
            _print_run_line(config, summary, elapsed)
            return 1
    reconcile_since = datetime.now(UTC) - reconcile.DEFAULT_WINDOW
    # One history.jsonl read, shared by the new-loss check and the retraction pass.
    history = reconcile.HistoryOnce(Path.home())
    reconcile_findings = reconcile.find_unrecoverable(
        config, since=reconcile_since, history=history
    )
    reconcile_known = reconcile.known_unrecoverable_uuids(config)
    reconcile_new = [f for f in reconcile_findings if f.session_uuid not in reconcile_known]
    _announce_unrecoverable(config, reconcile_new)
    retracted = reconcile.find_retractable(config, history=history)
    _retract_unrecoverable(config, retracted)
    open_before = reconcile.open_refusals(config)
    folders, broken = doctor.desync_detail(config, also=frozenset(open_before))
    claude_home = Path.home() / ".claude"
    _report_stray_temps(config, folders)
    since = doctor.batch_started_at(config.root)
    zone = config.archive_timezone
    fixed = 0
    pending = 0
    still_broken: list[str] = []
    held: dict[str, str] = {}
    refusals: list[tuple[str, str, str]] = []
    unresolved: set[str] = set()
    conn = catalog.open_catalog(config.root) if broken else None
    try:
        for folder, problems in broken:
            assert conn is not None
            session_uuid = folder.name.partition("_")[2]
            unresolved.add(session_uuid)
            # A uuid-less folder is named `session-<short>` (build.session_stem), so
            # its stem is a short, not a uuid (W-20261011-A02). Such a payload has no
            # versions, so its one row is its head.
            stem_short = build.short_from_stem(session_uuid)
            if stem_short is not None:
                row = conn.execute(
                    "SELECT short, hash FROM session "
                    "WHERE short = ? AND session_uuid IS NULL",
                    (stem_short,),
                ).fetchone()
            else:
                # The head, never the newest capture: with no vault the newest
                # row may be a copy the archive refused, and rendering it is a
                # no-op that would leave the folder "still broken" (#11437).
                row = conn.execute(
                    build.head_rank_cte(config, one_session=True)
                    + "SELECT short, hash FROM ranked WHERE rn = 1",
                    (session_uuid,),
                ).fetchone()
            if row is None:
                message = f"no catalog row for {session_uuid}"
                still_broken.append(f"{folder.name}: {message}")
                _log_repair_outcome(config, "error", None, message)
                continue
            short = cast(str, row[0])
            head_hash = cast(str, row[1])
            if config.archive_root is not None:
                # #13012: the transcript itself, before anything is judged by it.
                name = archive.restore_payload(
                    folder, claude_home, session_uuid, head_hash, warehouse_root=config.root
                )
                if name is not None:
                    _log_repair_outcome(
                        config, "ok", short, f"restored from ~/.claude: {name}"
                    )
                    problems = archive.verify_folder(folder, zone)
                    if not problems:
                        fixed += 1
                        unresolved.discard(session_uuid)
                        continue
            copies_ok = any(
                p.problem == "missing manifest.json" for p in problems
            ) and archive.copies_match_sources(folder, claude_home, session_uuid)
            refused = doctor.unexplained(
                folder, problems, head_hash, copies_match_sources=copies_ok
            )
            waiting = [
                p for p in refused
                if since is not None and doctor.pending_under_lock(folder, p, since)
            ]
            if waiting and len(waiting) == len(refused):
                # The running batch wrote these after its lock was taken and after
                # the manifest; its own build re-renders them (F1, item 2).
                detail = "; ".join(sorted({p.problem for p in waiting}))
                _log_repair_outcome(
                    config, "pending", short, f"pending, a batch is running: {detail}"
                )
                pending += 1
                continue
            if [p for p in refused if p not in waiting] and config.archive_root is not None:
                # Item 5: a byte-for-byte restore from ~/.claude when a source
                # hashes to the kept record; never an accept.
                restored = archive.restore_from_sources(
                    config.archive_root, folder, claude_home, session_uuid
                )
                if restored:
                    _log_repair_outcome(
                        config, "ok", short,
                        f"restored from ~/.claude: {', '.join(sorted(restored))}",
                    )
                    problems = archive.verify_folder(folder, zone)
                    if not problems:
                        fixed += 1
                        unresolved.discard(session_uuid)
                        continue
                    refused = doctor.unexplained(
                        folder, problems, head_hash, copies_match_sources=copies_ok
                    )
            if refused := [p for p in refused if p not in waiting]:
                detail = "; ".join(sorted({p.problem for p in refused}))
                message = f"left untouched, ccw cannot explain: {detail}"
                held[session_uuid] = f"{folder.name}: held, {message}"
                _log_repair_outcome(config, "error", short, f"still broken, {message}")
                refusals.append((session_uuid, folder.name, f"repair: {message}"))
                continue
            render = _render_quietly(short)
            if render.returncode != 0:
                detail = render.stderr.strip() or f"exit {render.returncode}"
                message = f"render failed: {detail}"
                still_broken.append(f"{folder.name}: {message}")
                _log_repair_outcome(config, "error", short, message)
                continue
            remaining = archive.verify_folder(folder, zone)
            if remaining:
                message = f"still broken: {remaining[0].problem}"
                still_broken.append(f"{folder.name}: {message}")
                _log_repair_outcome(config, "error", short, message)
                continue
            fixed += 1
            unresolved.discard(session_uuid)
            _log_repair_outcome(config, "ok", short, "fixed")
    finally:
        if conn is not None:
            conn.close()
    _announce_refusals(config, refusals)
    checked = {folder.name.partition("_")[2] for folder in folders}
    _resolve_refusals(
        config, [u for u in open_before if u in checked and u not in unresolved]
    )
    elapsed = _elapsed_since(started)
    open_after, summary = _write_repair_summary(
        config, RepairCounts(len(folders), fixed, len(still_broken), len(held), pending), elapsed
    )
    if not quiet:
        if reconcile_new:
            print(f"repair: {len(reconcile_new)} newly-confirmed unrecoverable session(s)")
        if retracted:
            print(f"repair: {len(retracted)} unrecoverable session(s) retracted as empty")
        if not broken:
            print(f"repair: 0 problems in the {len(folders)} most recently captured folder(s)")
        else:
            total_problems = sum(len(p) for _, p in broken)
            pending_note = f", {pending} pending behind a running batch" if pending else ""
            print(
                f"repair: {total_problems} problem(s) in {len(broken)} folder(s) of the "
                f"{len(folders)} most recently captured: {fixed} fixed, "
                f"{len(still_broken)} still broken, {len(held)} held{pending_note}"
            )
        if open_after:
            print(f"repair: {open_after} open refusal(s), see docs/operations.md")
    for line in [*still_broken, *held.values()]:
        print(f"  {line}", file=sys.stderr)
    # The one dated line, kept under --quiet too (W-20261010-A12, as in sweep).
    _print_run_line(config, summary, elapsed)
    # Item 6: exit 1 means repair ITSELF failed. A held folder is evidence kept,
    # counted in the `repair-summary` line the start-up hook reads on its clock.
    return 0 if not still_broken else 1


def _report_stray_temps(config: Config, folders: Sequence[Path]) -> None:
    """Name every temp-shaped file in the checked folders (W-20260929-A82 item
    1): never recorded, never deleted (R4), never an exit code. One log line
    per folder per run, on stderr too."""
    for folder in folders:
        strays = archive.stray_temp_files(folder)
        if not strays:
            continue
        names = ", ".join(p.relative_to(folder).as_posix() for p in strays)
        line = f"{folder.name}: stray temp file(s), never recorded: {names}"
        print(f"  {line}", file=sys.stderr)
        try:
            notify.append_log(
                config,
                {
                    "at": datetime.now(UTC).isoformat(),
                    "status": "repair-stray-temp",
                    "session": None,
                    "project": None,
                    "message": f"repair: {line}",
                    "elapsed_ms": None,
                    "session_uuid": folder.name.partition("_")[2],
                },
            )
        except Exception:  # noqa: BLE001 - a signal never fails repair (DESIGN 12)
            continue


def _resolve_refusals(config: Config, session_uuids: Sequence[str]) -> None:
    """Close each open refusal whose folder verified clean this run (restored,
    re-rendered, or fixed by a human), so it stops counting and the same
    problem later alerts again (W-20260929-A82 item 6)."""
    now_iso = datetime.now(UTC).isoformat()
    for session_uuid in session_uuids:
        try:
            notify.append_log(
                config,
                {
                    "at": now_iso,
                    "status": reconcile.REPAIR_REFUSAL_RESOLVED,
                    "session": None,
                    "project": None,
                    "message": "repair: refused folder verified clean again",
                    "elapsed_ms": None,
                    "session_uuid": session_uuid,
                },
            )
        except Exception:  # noqa: BLE001 - a signal never fails repair (DESIGN 12)
            continue


@dataclass(frozen=True)
class RepairCounts:
    """What one `ccw repair` run did, for its summary line (W-20261010-A12)."""

    checked: int
    fixed: int
    still_broken: int
    held: int
    pending: int


def _write_repair_summary(
    config: Config, counts: RepairCounts, elapsed_ms: int, note: str | None = None
) -> tuple[int, str]:
    """The ONE line per run the start-up hook reads (W-20260929-A82 item 6):
    how many refusals are open, counting EVERY session with an unresolved
    `repair-refused` record whether or not it is still in the 25-folder sample,
    and when the oldest was first refused, so the hook's time clock starts from
    the damage and not from today. Returns the open count and the message.

    W-20261010-A12: it also says what this run did (folders checked, fixed,
    still broken, held, pending) and how long it took, so it closes the
    run's `repair-started` line the way a `sweep: ` summary closes a sweep's.
    `note` replaces the work counts for a run that refused or crashed."""
    state = reconcile.open_refusals(config)
    oldest = min((r.first_at for r in state.values() if r.first_at), default=None)
    work = (
        f"{counts.checked} checked, {counts.fixed} fixed, {counts.still_broken} still broken, "
        f"{counts.held} held, {counts.pending} pending"
    )
    message = f"repair: {note or work}; {len(state)} open refusal(s)"
    try:
        notify.append_log(
            config,
            {
                "at": datetime.now(UTC).isoformat(),
                "status": reconcile.REPAIR_SUMMARY,
                "session": None,
                "project": None,
                "message": message,
                "elapsed_ms": elapsed_ms,
                "open_refusals": len(state),
                "oldest_refusal_at": oldest,
                "checked": counts.checked,
                "fixed": counts.fixed,
                "still_broken": counts.still_broken,
                "held": counts.held,
                "pending": counts.pending,
            },
        )
    except Exception:  # noqa: BLE001 - a signal never fails repair (DESIGN 12)
        pass
    return len(state), message

def _flag_value(args: Sequence[str], name: str) -> str | None:
    """The value of `--name VALUE` or `--name=VALUE`, or None. The whole name, so `--to`
    never shadows a longer flag that happens to start with it."""
    for i, arg in enumerate(args):
        if arg == f"--{name}" and i + 1 < len(args):
            return args[i + 1]
        if arg.startswith(f"--{name}="):
            return arg.partition("=")[2]
    return None


def _run_archive(args: Sequence[str]) -> int:
    """`ccw archive --to DIR [--verify] [--zone NAME] [--rebuild]` (ticket 19,
    slice 19h; incremental behaviour and `--rebuild` added ticket 30).

    Builds the archive-first tree BESIDE the warehouse it reads, or checks an
    existing one. Everything is validated UP FRONT and refused as a usage error
    before any work begins, because the alternative is discovering the target
    was wrong after writing several gigabytes into it.

    Incremental by default: a session whose folder already matches its current
    payload, render config and renderer version is skipped without being read.
    `--rebuild` regenerates every file regardless, mirroring `ccw build
    --rebuild`.

    `--marked` re-hashes sub-agents and side files only where a writer marked the
    folder since the last recorded check (#11481). It is for a run that `--verify`
    follows, because verify hashes every one of them.

    `--verify` writes nothing at all. That claim is not left to inspection: an
    oracle test snapshots the tree and compares it afterwards, since exit 0 plus
    output is NOT evidence that nothing happened (learned 2026-08-01, when
    `ccw sweep -h` imported 13,836 sessions while appearing to print help).

    THE TARGET MUST CARRY THE ROOT MARKER (ticket 44a). A build into DIR is
    refused unless `DIR/_archive-root.json` names the zone in use, so a stale or
    unmounted directory can never become a second archive. `--init` is the one
    way the marker is written: it marks DIR (empty, or an existing tree without
    one) and STOPS, so adopting a large tree never turns into a full rebuild by
    accident. It refuses a marker that names another zone, and creates DIR but
    never DIR's parents.
    """
    config = _load(args)
    target_raw = _flag_value(args, "to")
    if target_raw is None:
        print("Error: archive requires --to DIR", file=sys.stderr)
        return 2
    target = Path(target_raw).expanduser()

    zone = _flag_value(args, "zone") or config.archive_timezone
    try:
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError):
        print(f"Error: --zone is not a known IANA zone: {zone!r}", file=sys.stderr)
        return 2

    if "--verify" in args:
        if "--init" in args:
            print("Error: --init and --verify do not combine; run them separately", file=sys.stderr)
            return 2
        return _archive_verify(target, zone)

    # The targets that would make this destructive: the warehouse itself (the
    # new tree on top of the vault it reads from), anywhere inside it (where
    # `ccw build` prunes), or a directory that contains it (W-20260929-A101).
    # Refused before any work, never attempted and reported afterwards (R5).
    overlap = layout_problem(target, config.root)
    if overlap is not None:
        print(f"Error: --to must not overlap the warehouse itself: {overlap}", file=sys.stderr)
        return 2

    if "--init" in args:
        try:
            wrote = archive.init_root(target, zone)
        except archive.ArchiveRootRefused as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        except OSError as exc:
            print(f"Error: {target} could not be marked: {exc}", file=sys.stderr)
            return 1
        verb = "marked" if wrote else "already marked"
        print(f"archive: {target} {verb} as the archive root for {zone}")
        return 0
    started = time.monotonic()
    _log_job_started(config, "archive")
    with _crash_logged(config, "archive", started):
        return _archive_body(
            config, target, zone, "--rebuild" in args, started, marked="--marked" in args
        )


def _archive_body(
    config: Config, target: Path, zone: str, rebuild: bool, started: float, *, marked: bool
) -> int:
    """`ccw archive`'s build run after its start line (see `_run_archive`)."""
    try:
        archive.require_root(target, zone, warehouse_root=config.root)
    except archive.ArchiveRootRefused as exc:
        print(f"Error: {exc}", file=sys.stderr)
        _end_refused(config, "archive", str(exc), started)
        return 1
    # The marks and the recorded check are this warehouse's own archive's, so any
    # other target gets the full check, and so does any doubt (`dirty_folders`).
    recheck = (
        archive.dirty_folders(config.root, target)
        if marked and config.archive_root is not None and target == config.archive_root
        else None
    )
    report = archive.migrate(
        config.root, target, build.render_options(config), zone,
        rebuild=rebuild, recheck_only=recheck,
    )
    if report.lock_held:
        # R14/R10: a refusal is named and exits non-zero, never counted as a
        # run that wrote nothing successfully. report.summary() reads "refused: ...".
        print(f"archive: {report.summary()}", file=sys.stderr)
        _end_refused(config, "archive", report.summary().removeprefix("refused: "), started)
        return 1
    # After the folders, because a project.json for a project with no surviving
    # session folder would describe nothing.
    projects = archive.write_project_files(config.root, target)
    for hash_, why in report.failed:
        print(f"archive: FAILED {hash_[:16]}: {why}", file=sys.stderr)
    for hash_ in report.skipped_not_a_session:
        print(f"archive: not a session (no sessionId) {hash_[:16]}", file=sys.stderr)
    # W-20261010-A12 (Gavin, 2026-10-10): logged like sweep and repair, a start
    # above and this run summary, so all three scheduled jobs leave the same
    # record. Its only other writes under config.root are older ones: a
    # `writer-held` line per folder `migrate` holds for repair (archive.record_hold)
    # and its batch lock file, created and removed. Everything else under the
    # warehouse is untouched (test_archive_cli.py pins it). `--verify` and
    # `--init` return before the start line and still write nothing.
    summary = f"{report.summary()}, {projects} project.json written"
    elapsed = _elapsed_since(started)
    _log_run_summary(config, "archive", "error" if report.failed else "ok", summary, elapsed)
    _print_run_line(config, f"archive: {summary}", elapsed)
    return 1 if report.failed else 0


# Folders between two progress lines of `ccw archive --verify` (#12213): it runs
# for an hour or more over a network share and said nothing until its total.
VERIFY_PROGRESS_EVERY = 5_000


def _archive_verify(target: Path, zone: str) -> int:
    """Archive integrity over a whole tree (ruling (b), 2026-08-02).

    A missing tree is an ERROR, never an empty pass: verifying nothing and
    reporting zero problems is the failure mode that reads as success.
    """
    if not target.is_dir():
        print(f"Error: no archive at {target}", file=sys.stderr)
        return 2
    folders = 0
    problems = 0
    # Checked in a bounded pool, one chunk at a time so problems still print
    # as the walk goes (ticket 46, W-20260929-A91: 3h10m one folder at a time
    # on the network share). A folder whose read raised is one named problem,
    # and the rest are still checked (R10); before the pool it ended the run.
    every = list(archive.walk_folders(target))
    for chunk in parallel.chunks(every):
        checked = parallel.map_reads(
            lambda folder: archive.verify_folder(folder, zone), chunk, weigh=archive.payload_bytes
        )
        for folder, read in zip(chunk, checked, strict=True):
            folders += 1
            if read.error is not None:
                found = [f"could not be verified: {type(read.error).__name__}: {read.error}"]
            else:
                found = [problem.problem for problem in read.get()]
            for problem in found:
                problems += 1
                print(f"archive: {folder.parent.name}/{folder.name}: {problem}", file=sys.stderr)
            if folders % VERIFY_PROGRESS_EVERY == 0:
                print(
                    f"archive: verify: {folders} of {len(every)} folders checked,"
                    f" {problems} problems so far",
                    file=sys.stderr,
                    flush=True,
                )
    if not folders:
        print(f"Error: no session folders under {target}", file=sys.stderr)
        return 2
    print(f"archive: {folders} folders checked, {problems} problems")
    return 1 if problems else 0


def _run_list() -> int:
    """`ccw list` (#11540): one file at the top of the archive that names every session
    file, its size and its time. For a timer, after the sweep: it takes no lock, says one
    line, and a failure leaves the last list as it was, to grow old. Exit 1 when the
    archive could not be listed or written, 2 when there is no proven archive."""
    config = _load(())
    root = config.archive_root
    if root is None:
        print("Error: list needs an archive (no [archive_root] is set)", file=sys.stderr)
        return 2
    problem = archive.root_problem(root, config.archive_timezone, warehouse_root=config.root)
    if problem is not None:
        print(f"Error: {problem}", file=sys.stderr)
        return 2
    try:
        count = session_list.write(root, datetime.now(UTC))
    except (OSError, ValueError) as exc:
        print(f"list: not written, the last list stays: {exc}", file=sys.stderr)
        return 1
    print(f"list: {count} files in {root / session_list.FILE}")
    return 0


def _run_holds(args: Sequence[str]) -> int:
    """`ccw holds` (#11586): print back, unchanged, each `sha256 TAB path` line whose
    file and archived copy were both read just now and both match. Everything else
    is counted on stderr, and every error is named there. Exit 0 when each line got
    an answer, 1 when a file could not be read or a line was malformed, 2 when the
    archive itself cannot answer. A caller acts on the printed lines alone.
    `--allow-missing-owner-lines` also prints a file that lacks only session-owner
    lines the archive has, and stderr counts those apart."""
    yes = (holds.HELD, holds.HELD_BUT_OWNER_LINES)
    config = _load(())
    root = config.archive_root
    if config.send_only:
        # Its own archive stopped. The one the server keeps is read through the view.
        try:
            root = afar.view_folder(config)
        except ask.Failed as exc:
            print(f"Error: {exc.said}", file=sys.stderr)
            return 2
    if root is None:
        print("Error: holds needs an archive (no [archive_root] is set)", file=sys.stderr)
        return 2
    problem = None if config.send_only else archive.root_problem(
        root, config.archive_timezone, warehouse_root=config.root
    )
    if problem is not None:
        print(f"Error: {problem}", file=sys.stderr)
        return 2
    counts: dict[str, int] = {}
    try:
        for answer in holds.answers(
            root,
            sys.stdin.read().split("\n"),
            owner_lines_may_be_missing="--allow-missing-owner-lines" in args,
        ):
            counts[answer.verdict] = counts.get(answer.verdict, 0) + 1
            if answer.verdict in yes:
                print(answer.line, flush=True)
            elif answer.verdict == holds.ERROR:
                print(f"holds: {answer.why}: {answer.line}", file=sys.stderr)
    except OSError as exc:
        print(f"Error: the archive could not be listed: {exc}", file=sys.stderr)
        return 2
    rest = "".join(f", {n} {name}" for name, n in sorted(counts.items()) if name != holds.HELD)
    print(
        f"holds: {sum(counts.get(kind, 0) for kind in yes)} of {sum(counts.values())} held{rest}",
        file=sys.stderr,
    )
    return 1 if counts.get(holds.ERROR) else 0


def _run_send(args: Sequence[str]) -> int:
    """`ccw send` (#11540): what is new goes to the server, and the answer is yes, no or
    cannot tell. See `sending.py`."""
    minutes = sending.WAIT_MINUTES
    rest = [
        word
        for one in args
        for word in (one.split("=", 1) if one.startswith("--wait=") else [one])
    ]
    if "--wait" in rest:
        at = rest.index("--wait")
        value = rest[at + 1] if at + 1 < len(rest) else ""
        if not (value.isascii() and value.isdigit()):
            print("Error: --wait needs a whole number of minutes", file=sys.stderr)
            return 2
        minutes = int(value)
        del rest[at : at + 2]
    loose = [
        one
        for index, one in enumerate(rest)
        if not one.startswith("-") and (index == 0 or rest[index - 1] != "--config")
    ]
    if loose:
        print(f"Error: send takes no {loose[0]!r}", file=sys.stderr)
        return 2
    config = _load(args)
    if "--after-session" in rest:
        sending.after_session(config)
        return 0
    full = "--all" in rest
    if "--dry-run" in rest:
        answer = sending.dry_run(config, full=full)
    else:
        answer = sending.run(config, full=full, wait_minutes=minutes)
    where = sys.stderr if answer.code == sending.OFF else sys.stdout
    print("\n".join(answer.lines), file=where)
    return answer.code


def _folders_named(args: Sequence[str], verb: str, names: Sequence[str]) -> list[Path] | None:
    """The folders these required flags name, or None once the fault is told."""
    found: list[Path] = []
    for name in names:
        raw = _flag_value(args, name)
        if not raw:
            print(f"Error: {verb} requires --{name} DIR", file=sys.stderr)
            return None
        found.append(Path(raw).expanduser())
    return found


def _run_intake(args: Sequence[str]) -> int:
    """`ccw intake --at DIR` (#11540): the server takes in each finished batch. Counts
    only on stdout; the names are in the receipt, which the machine reads back. Exit 0
    when all of it is held or there was nothing, 1 when a file is not, 2 on a wrong
    call. Another intake at work is a skip, exit 0: the timer comes round again."""
    named = _folders_named(args, "intake", ("at",))
    if named is None:
        return 2
    place = named[0]
    if not (place / intake.DROP_DIR).is_dir():
        print(f"Error: no {intake.DROP_DIR}/ folder in {place}", file=sys.stderr)
        return 2
    try:
        receipts = intake.take(place)
    except send.Busy as exc:
        print(f"intake: skipped: {exc}")
        return 0
    except OSError as exc:
        print(f"intake: stopped: {exc}", file=sys.stderr)
        return 1
    for one in receipts:
        end = f", {one.error}" if one.error else ""
        said = "yes" if one.ok else "no"
        print(f"intake: {one.batch}: {said}, {one.held} of {one.listed} held{end}")
    if not receipts:
        print("intake: nothing new")
    return 0 if all(one.ok for one in receipts) else 1


# Whatever the file says of its own size: the largest session known is 0.6 GB (#11540).
_UNPACKED_MOST = 10**9


def _unzstd(path: Path) -> bytes:
    """A `.zst` file's bytes, from the zstd program. Python 3.13 has no reader for it.
    One that unpacks to more than any session is given up on, not read to its end.
    Anything else that opens a packed file the machine sent goes through here."""
    call = ["zstd", "-dcq", "--", str(path)]
    with subprocess.Popen(call, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as unpacking:
        assert unpacking.stdout is not None
        data = unpacking.stdout.read(_UNPACKED_MOST + 1)
        if len(data) > _UNPACKED_MOST:
            unpacking.kill()
            raise ValueError(f"unpacks to more than {_UNPACKED_MOST:,} bytes")
    if unpacking.returncode:
        raise subprocess.CalledProcessError(unpacking.returncode, call)
    return data


def _run_compare(args: Sequence[str]) -> int:
    """`ccw compare` (#11540): the night's line on stdout, then a `phone: ` line that holds
    counts and fixed words only. Exit 0 for a clean night, 1 for one that is not, 2 when
    the call is wrong and no night was counted."""
    named = _folders_named(args, "compare", ("mac", "server", "at", "state"))
    if named is None:
        return 2
    mac, server, place, state = named
    try:
        night = compare.night(
            mac,
            server,
            place,
            state,
            zone=_flag_value(args, "zone") or _load(()).archive_timezone,
            unpack=_unzstd,
        )
    except ValueError as exc:
        print(f"Error: compare: {exc}", file=sys.stderr)
        return 2
    print(night.line())
    print(f"phone: {night.phone_line()}")
    return 0 if night.clean else 1


def _run_reindex(args: Sequence[str]) -> int:
    """`ccw reindex [--from DIR] [--to DIR] [--dry-run]` (ticket 27, slice 27.1).

    Rebuilds `catalog.sqlite` from the archive tree alone, which is what turns
    DESIGN 15's "the catalog is a disposable index" from a claim into a property
    anyone can demonstrate.

    `--to` exists so the rebuild can be PROVED against a real archive without
    replacing the catalog a live capture hook is writing to (27.2).
    """
    config = _load(args)
    source_raw = _flag_value(args, "from")
    source = Path(source_raw).expanduser() if source_raw else config.archive_root
    if source is None:
        print("Error: reindex requires --from DIR (no [archive_root] is set)", file=sys.stderr)
        return 2
    if not source.is_dir():
        print(f"Error: no archive at {source}", file=sys.stderr)
        return 2

    target_raw = _flag_value(args, "to")
    target = Path(target_raw).expanduser() if target_raw else config.root

    dry_run = "--dry-run" in args
    report = reindex.rebuild(source, target, dry_run=dry_run)

    for name, why in report.failed:
        print(f"reindex: FAILED {name}: {why}", file=sys.stderr)
    if not report.sessions:
        # Rebuilding nothing and exiting 0 is the failure mode that reads as
        # success, exactly as `archive --verify` refuses an empty tree.
        print(f"Error: no session folders under {source}", file=sys.stderr)
        return 2

    for name in report.sidecar_unreadable:
        print(f"reindex: unreadable project.json in {name}, label from the folder name")
    if report.sidecar_missing:
        print(
            f"reindex: {len(report.sidecar_missing)} project folder(s) had no project.json;"
            " label taken from the folder name and NO aliases recovered"
            f" ({', '.join(sorted(report.sidecar_missing)[:5])}"
            f"{', ...' if len(report.sidecar_missing) > 5 else ''})"
        )
    # F6: an incomplete restore that presents itself as complete is the defect
    # class this project exists to ban, so the losses are printed every time.
    print(
        "reindex: capture_event history is NOT recoverable from the tree, and an"
        " archive folder holds one copy per session uuid, so superseded versions"
        " are not restored either"
    )
    if report.new_ids:
        print(
            f"reindex: {report.new_ids} project(s) got a new id, not known to a catalog"
            " here before: check any [project.<id>] settings in config.toml"
            " against `ccw project list`"
        )
    print(f"{report.summary()}{' (dry run, nothing written)' if dry_run else ''}")
    if dry_run:
        print(f"reindex: would write {target / 'catalog.sqlite'}")
    return 1 if report.failed else 0


_SEARCH_VALUE_FLAGS = frozenset(
    {"--machine", "--project", "--since", "--until", "--limit", "--config"}
)


def _search_words(args: Sequence[str]) -> list[str]:
    """The positional WORDS of `ccw search`: every argument that is not a flag
    or a flag's value. A word that starts with `-` cannot be typed (the
    unknown-flag check refuses it first), which `--fts` with quotes avoids."""
    words: list[str] = []
    skip = False
    for arg in args:
        if skip:
            skip = False
            continue
        if arg.startswith("-"):
            name, separator, _value = arg.partition("=")
            skip = name in _SEARCH_VALUE_FLAGS and not separator
            continue
        words.append(arg)
    return words


def _asks(config: Config) -> bool:
    """Whether the server answers for this machine. A wrong `[ask]` counts too: then the
    verb stops, since what this machine holds may be old (#11540)."""
    return config.ask is not None or config.ask_problem is not None


def _run_answer(args: Sequence[str]) -> int:
    """`ccw answer` (#11540): one question on stdin, its answer on stdout. It takes no
    argument at all, so nothing but the question can change what it does."""
    if args:
        print("Error: answer takes no argument; the question comes on stdin", file=sys.stderr)
        return 2
    return answer.run(
        {
            "status": lambda _args: answer.Ran(_status_here(load_config())),
            "health": lambda _args: answer.Ran(_health_here(load_config())),
            "search": _answer_search,
            "find": _answer_find,
        }
    )


def _health_here(config: Config) -> int:
    report = doctor.archive_health(config)
    print(doctor.archive_health_text(report))
    return 0 if report.ok else 1


def _run_health(args: Sequence[str]) -> int:
    """`ccw health` (#11540): asked of the server when `[ask]` names one; else of the
    archive this machine keeps. `ccw doctor` is about this machine alone."""
    config = _load(args)
    return ask.show(config, "health") if _asks(config) else _health_here(config)


def _answer_search(args: Sequence[str]) -> answer.Ran:
    asked = _search_query(args)
    if isinstance(asked, str):
        print(f"Error: {asked}", file=sys.stderr)
        return answer.Ran(2)
    try:
        found = search.look(load_config(), dataclasses.replace(asked, mask=True))
    except search.NoIndex as exc:
        raise menu.Refused(
            "the server has no search index yet; its nightly run makes one"
        ) from exc
    except search.Busy as exc:
        raise menu.Refused(answer.BUSY_SAID, menu.BUSY) from exc
    except search.SearchError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return answer.Ran(2)
    return answer.Ran(0, found.as_row())


def _answer_find(args: Sequence[str]) -> answer.Ran:
    window, problem = _window_flags(args)
    if problem is not None:
        print(f"Error: {problem}", file=sys.stderr)
        return answer.Ran(2)
    keys = [] if window != (None, None) else list(args)
    keep = functools.partial(in_window, window=window)
    return answer.Ran(0, afar.rows(load_config(), keys, keep))


def _search_query(args: Sequence[str]) -> search.Query | str:
    """What was typed after `ccw search`, or what is wrong with it."""
    window, problem = _window_flags(args)
    if problem:
        return problem
    limit_raw = _flag_value(args, "limit")
    try:
        limit = int(limit_raw) if limit_raw is not None else 20
    except ValueError:
        limit = 0
    if limit < 1:
        return f"--limit {limit_raw!r} is not a whole number of at least 1"
    words = _search_words(args)
    if not words:
        return "search needs WORDS (or --update to refresh the index)"
    return search.Query(
        words=tuple(words),
        raw_fts="--fts" in args,
        messages="--messages" in args,
        machine=_flag_value(args, "machine"),
        project=_flag_value(args, "project"),
        include_hidden="--all" in args,
        limit=limit,
        keep=lambda first: in_window(first, window),
    )


def _run_search(args: Sequence[str]) -> int:
    """`ccw search WORDS...` and `ccw search --update [--rebuild]` (#8549).

    Read-only on every archive root by construction: the only file this verb
    writes is `<warehouse>/search.sqlite`, the disposable index. With `[ask]` the
    server answers for its own archive, and this index for the other machines'."""
    config = _load(args)
    if "--update" in args:
        return _search_update(config, rebuild="--rebuild" in args)
    if "--rebuild" in args:
        print("Error: --rebuild goes with --update", file=sys.stderr)
        return 2
    query = _search_query(args)
    if isinstance(query, str):
        print(f"Error: {query}", file=sys.stderr)
        return 2
    if _asks(config):
        code, found = ask.search_both(config, query, args)
    else:
        try:
            code, found = 0, search.look(config, query)
        except search.SearchError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
    if found is not None:
        _print_found(found, query)
    return code


def _print_found(found: search.Found, query: search.Query) -> None:
    for row in found.rows:
        print(f"{row.machine}  {row.text}")
        print(f"    {row.snippet}")
    noun = "message" if query.messages else "session"
    plural = "s" if found.total != 1 else ""
    print(f"search: {len(found.rows)} of {found.total} matching {noun}{plural} shown")
    if found.left_out:
        print(f"search: {found.left_out} more were left out: the answer would be too long")
    if len(found.labels) > 1:
        print(f"search: --project matched {len(found.labels)} labels: {', '.join(found.labels)}")
    for machine, note in found.notes:
        print(f"search: note: {machine}: {note}")


def _search_update(config: Config, *, rebuild: bool) -> int:
    """`ccw search --update`: refresh the index, one summary line per root."""
    if config.ask is not None and not config.search_roots:
        print("search: nothing to update here: the server keeps the index")
        return 0
    if not search.roots_of(config):
        print(
            "Error: nothing to search: set archive_root, or [search.roots.<machine>] tables"
            " with a path each",
            file=sys.stderr,
        )
        return 2
    for problem in config.config_errors:
        if problem.startswith("[search"):
            print(f"search: config: {problem}", file=sys.stderr)
    report = search.locked_update(config, rebuild=rebuild)
    if report is None:
        print("Error: another `ccw search --update` is running", file=sys.stderr)
        return 1
    for root in report.roots:
        swept = f"; last swept {search.local_time(root.heartbeat)}" if root.heartbeat else ""
        if root.status == "sweep-running":
            print(
                f"search: {root.machine}: SKIPPED, a ccw sweep, build or archive run is"
                " writing this machine's own archive; its rows are kept from the last update"
            )
            continue
        if root.status == "not-reachable":
            print(
                f"search: {root.machine}: not reachable at {root.path} (no archive root"
                " marker there); its rows are kept from the last update"
            )
            continue
        for name, why in root.failed:
            print(f"search: FAILED {root.machine} {name}: {why}", file=sys.stderr)
        mounted = ""
        if root.mounted:
            mounted = (
                " (mounted for this run; NOT unmounted, see above)"
                if root.unmount_failed
                else " (mounted for this run, then unmounted)"
            )
        for point, problem in root.unmount_failed:
            print(
                f"search: {root.machine}: could not unmount {point}: {problem}", file=sys.stderr
            )
        print(
            f"search: {root.machine}: {root.folders} folder(s), {root.read} read,"
            f" {root.unchanged} unchanged, {root.removed} removed,"
            f" {len(root.failed)} failed{mounted}{swept}"
        )
    for machine, count in report.dropped_machines:
        print(
            f"search: {machine}: no longer in [search.roots]; its {count} session(s) left the index"
        )
    if config.ask_machine is not None:
        print(f"search: {config.ask_machine}: left alone, the server indexes this one")
    print(f"search: index {report.index}")
    return 0 if report.ok else 1


def _print_plan(plan: relocate.RelocatePlan, header: str) -> None:
    """One rendering of a relocate plan, shared by the dry-run and the apply path (R9)."""
    print(header)
    for edit in plan.edits:
        print(f"  {edit.kind}: {edit.target}: {edit.detail}")


def _run_relocate(args: Sequence[str]) -> int:
    """`ccw relocate <repo> --to <new> [--apply] [--yes]` (DESIGN section 11).

    Dry-run is the DEFAULT: without --apply it prints the plan (including the target
    path) and mutates nothing outside the warehouse; it reads the catalog only when one
    already exists, so a dry-run never materializes state. --apply is gated behind an
    explicit yes (--yes or an
    interactive prompt); a non-TTY stdin without --yes aborts having changed nothing
    (R13/F10). A refusal from the pre-flight (existing target, cross-device, unwritable
    inventory) names the item on stderr with the Error: contract and exits 1 having
    mutated nothing; a content-rewrite failure halts the container renames (F7)."""
    rest = args[1:]
    do_apply = "--apply" in rest
    assume_yes = "--yes" in rest
    claim_ambiguous = "--claim-ambiguous" in rest
    # Track which tokens a flag consumed so --to's operand can never be mistaken for the
    # positional <repo> (a mixed-up plan would collect consent for the wrong operation).
    new_str: str | None = None
    positionals: list[str] = []
    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg == "--to":
            if i + 1 >= len(rest) or rest[i + 1].startswith("-"):
                print("Error: --to requires a path", file=sys.stderr)
                return 2
            new_str = rest[i + 1]
            i += 2
            continue
        if arg.startswith("--to="):
            new_str = arg[len("--to=") :]
        elif not arg.startswith("-"):
            positionals.append(arg)
        i += 1
    if not positionals:
        print("Error: relocate requires <repo>", file=sys.stderr)
        return 2
    if not new_str:
        print("Error: relocate requires --to <new-path>", file=sys.stderr)
        return 2
    repo_str = positionals[0]
    # Refuse BEFORE planning: with HOME unset every encoded-dir candidate and the
    # source-transcript guard go inert, so even the dry-run would print a plan that
    # cannot be honoured (ticket 12a finding 2, R5/F7).
    home_problem = relocate.home_error()
    if home_problem:
        print(f"Error: {home_problem}", file=sys.stderr)
        return 1
    config = load_config()
    repo_path, new_path = Path(repo_str), Path(new_str)
    plan = relocate.plan_relocate(config, repo_path, new_path, claim_ambiguous=claim_ambiguous)
    if not do_apply:
        _print_plan(plan, f"relocate (dry-run): {repo_path} -> {new_path}")
        # Count the edits this run would MAKE. Skips are printed above by name (R10) but
        # counting a refusal as planned work overstates the blast radius before consent.
        planned = relocate.planned_changes(plan)
        print(f"{len(planned)} edits planned; re-run with --apply to execute")
        return 0
    # SHOW the plan on the apply path too, before asking. Consent for a set the operator
    # never saw is not consent (R13); the edit list used to appear on the dry-run path
    # only, so the run that actually mutates the world was the silent one.
    _print_plan(plan, f"relocate: {repo_path} -> {new_path}")
    if not _consented(assume_yes, f"Relocate {repo_path} to {new_path}? [y/N] "):
        print("relocate aborted: no consent (use --yes)", file=sys.stderr)
        return 2
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f")
    backup_dir = config.root / "backups" / stamp
    try:
        report = relocate.apply_relocate(
            config, plan, backup_dir=backup_dir, claim_ambiguous=claim_ambiguous
        )
    except Exception as exc:  # never a traceback over a partly-mutated world (R5/F7)
        print(f"Error: relocate failed: {exc}", file=sys.stderr)
        print(f"backups and journal (if written): {backup_dir}", file=sys.stderr)
        return 1
    if any(outcome.action == relocate.LOCK_HELD_ACTION for outcome in report.outcomes):
        print("relocate refused: lock held by a live holder", file=sys.stderr)
        return 2
    for outcome in report.outcomes:
        if outcome.action == "skipped":
            print(f"relocate skipped: {outcome.item}: {outcome.detail}", file=sys.stderr)
    failures = report.failures
    for outcome in failures:
        print(f"Error: {outcome.item}: {outcome.detail or outcome.action}", file=sys.stderr)
    if failures:
        # Say what WAS already changed and where the originals are, so a halted run is
        # recoverable by hand instead of leaving the operator to guess (F6/R10).
        changed = relocate.applied_changes(report)
        if changed:
            print(f"relocate halted after {len(changed)} change(s):", file=sys.stderr)
            for outcome in changed:
                print(f"  {outcome.action}: {outcome.item}", file=sys.stderr)
            print(f"originals and journal: {backup_dir}", file=sys.stderr)
        return 1
    # A file whose layout could not be preserved is NAMED, not merely counted: relocate
    # promised to rewrite path refs, so any extra transformation has to be visible (F6/R10).
    for outcome in report.outcomes:
        if outcome.action == "rewritten" and (outcome.detail or "").startswith("reformatted"):
            print(f"relocate {outcome.detail.split(' ->')[0]}: {outcome.item}", file=sys.stderr)
    # CHANGES, not outcomes: skipped entries were reported by name above and must not be
    # counted as things this run did (F6 - the number has to mean what it says).
    print(f"relocate: {repo_path} -> {new_path} ({len(relocate.applied_changes(report))} changes)")
    return 0


def _share_flags(rest: Sequence[str]) -> tuple[list[str], str | None, bool, bool]:
    """Split `ccw share` args into (session_keys, out_dir, allow_findings, exposed).

    Positional non-flag args are s:<key> session keys; `--out DIR` names the destination;
    `--allow-findings` ships secret-shaped content verbatim; `--EXPOSED` opens the
    unscrubbed-publish comparison gate (DESIGN section 9 amendment)."""
    sessions: list[str] = []
    out: str | None = None
    allow = False
    exposed = False
    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg == "--out":
            out = rest[i + 1] if i + 1 < len(rest) else None
            i += 2
        elif arg.startswith("--out="):
            out = arg[len("--out=") :]
            i += 1
        elif arg == "--allow-findings":
            allow = True
            i += 1
        elif arg == "--EXPOSED":
            exposed = True
            i += 1
        elif arg in ("--since", "--until"):
            i += 2  # the value belongs to the flag, never to the session list
        elif arg.startswith(("--since=", "--until=")):
            i += 1
        elif not arg.startswith("-"):
            sessions.append(arg)
            i += 1
        else:
            i += 1
    return sessions, out, allow, exposed


def _exposed_choice() -> str:
    """The --EXPOSED three-way gate. A non-TTY (pipe, cron, here-string) is NEVER
    consent: it returns 'A' (abort). Typing the literal word EXPOSED -> 'E';
    's'/'scrubbed' -> 'S'; anything else -> 'A'."""
    if not sys.stdin.isatty():
        return "A"
    try:
        answer = sys.stdin.readline()
    except (OSError, EOFError):
        return "A"
    stripped = answer.strip()
    if stripped == "EXPOSED":
        return "E"
    if stripped.lower() in ("s", "scrubbed"):
        return "S"
    return "A"


def _run_share_exposed(
    config: Config,
    sessions: list[str],
    out_path: Path,
    window: "share.WindowFilter | None" = None,
    chosen: share.Chosen | None = None,
) -> int:
    """The `ccw share ... --EXPOSED` gate: render a scrubbed and an unscrubbed site
    to staging, print the byte-size + redaction comparison, and publish per the
    operator's typed choice. Nothing reaches --out until they confirm; a non-TTY
    aborts (DESIGN section 9 amendment, 2026-07-23)."""
    comparison = share.prepare_comparison(config, tuple(sessions), window, chosen)
    warn = sys.stderr
    print("!! --EXPOSED: this would publish UNSCRUBBED content. Nothing published yet.", file=warn)
    print("   Both versions rendered for comparison:", file=warn)
    print(f"     SCRUBBED (normal): {comparison.scrubbed_dir}", file=warn)
    print(f"     EXPOSED  (raw):    {comparison.exposed_dir}", file=warn)
    print(f"   {'session':<30}{'scrubbed':>11}{'exposed':>11}{'delta':>9}", file=warn)
    for label, scrubbed_bytes, exposed_bytes in comparison.per_session:
        delta = exposed_bytes - scrubbed_bytes
        print(
            f"   {label[:30]:<30}{scrubbed_bytes:>11,}{exposed_bytes:>11,}{delta:>+9,}",
            file=warn,
        )
    print(f"   redactions scrubbing removes: {len(comparison.hits)}", file=warn)
    print(f"   secret-shaped findings:       {len(comparison.findings)}", file=warn)
    print(f"   report: {comparison.scrubbed_dir / 'redaction-report.json'}", file=warn)
    print("   [E] publish EXPOSED to --out  (type EXPOSED to confirm)", file=warn)
    print("   [S] publish SCRUBBED to --out", file=warn)
    print("   [A] abort, publish nothing", file=warn)
    print("   > ", end="", file=warn)
    choice = _exposed_choice()
    if choice == "A":
        share.discard_comparison(comparison)
        print("share --EXPOSED: aborted, nothing published.", file=sys.stderr)
        return 1
    share.commit_comparison(comparison, out_path, keep_exposed=choice == "E")
    kept = "EXPOSED + SCRUBBED" if choice == "E" else "SCRUBBED only"
    print(f"share --EXPOSED: published {kept} -> {out_path}")
    return 0


def _typed(args: Sequence[str], name: str) -> str | None:
    """The last value typed for `--name`, in either spelling."""
    found: str | None = None
    for index, arg in enumerate(args):
        if arg == f"--{name}" and index + 1 < len(args):
            found = args[index + 1]
        elif arg.startswith(f"--{name}="):
            found = arg.partition("=")[2]
    return found


def _run_share(args: Sequence[str]) -> int:
    """`ccw share s:<key> ... --out DIR [--allow-findings]`: sanitized static-site export.

    Redaction runs on copies only; the store and personal projections stay full fidelity
    (R4). A secret-shaped finding aborts the whole share (nothing written) and exits
    non-zero unless --allow-findings ships it verbatim (DESIGN section 9). A short with no
    current/visible head is skipped and named, and makes the exit non-zero (R10), while
    the resolvable sessions are still shared."""
    rest = args[1:]
    sessions, out, allow, exposed = _share_flags(rest)
    window, problem = _window_flags(rest)
    if problem is not None:
        print(f"Error: {problem}", file=sys.stderr)
        return 1
    windowed = window != (None, None)
    if sessions and windowed:
        print(
            "Error: ccw share selects by s:<key> hashes OR by --since/--until, "
            "never both; pick one",
            file=sys.stderr,
        )
        return 1
    if not out:
        print("Error: ccw share requires --out DIR", file=sys.stderr)
        return 2
    if not sessions and not windowed:
        print(
            "Error: ccw share requires at least one s:<key> or a --since/--until window",
            file=sys.stderr,
        )
        return 2
    out_path = Path(out)
    if _out_under_warehouse(out):
        print(
            "Error: --out must not be inside the warehouse store, projections or archive",
            file=sys.stderr,
        )
        return 2
    if out_path.exists() and not out_path.is_dir():
        print(f"Error: --out {out_path} exists and is not a directory", file=sys.stderr)
        return 2
    config = load_config()
    chosen: share.Chosen | None = None
    if _asks(config):
        days = {name: value for name in ("since", "until") if (value := _typed(rest, name))}
        places = afar.find_or_say(config, "share", sessions, days)
        if isinstance(places, int):
            return places
        skipped = tuple(key for key, _why in places.absent)
        chosen = share.Chosen(places.sessions, skipped, places.read)
    if exposed:
        # The unscrubbed-publish gate owns its own comparison + consent + writes.
        keep = functools.partial(in_window, window=window) if windowed else None
        return _run_share_exposed(config, sessions, out_path, keep, chosen)
    # Refuse to write into a populated dir we do not recognize as a prior share, so a
    # stray --out never overwrites unrelated files (F9-conservative; the export deletes
    # nothing, but it does overwrite its own filenames).
    if (
        out_path.is_dir()
        and any(out_path.iterdir())
        and not (out_path / "redaction-report.json").exists()
    ):
        print(
            f"Error: --out {out_path} is not empty and is not a prior share; "
            "point --out at a new or previously-shared directory",
            file=sys.stderr,
        )
        return 2
    keep = functools.partial(in_window, window=window) if windowed else None
    report = share.share(
        config,
        tuple(sessions),
        out_path,
        allow_findings=allow,
        window=keep,
        timezone=_flag_value(rest, "zone"),
        chosen=chosen,
    )
    if report.findings and not allow:
        for finding in report.findings:
            print(
                f"share: secret-shaped {finding.pattern} in {finding.file} line "
                f"{finding.line}; nothing written. Re-run with --allow-findings to ship it.",
                file=sys.stderr,
            )
        return 1
    for key in report.skipped:
        print(f"share: skipped {key}: no current session", file=sys.stderr)
    for key in report.errored:
        print(f"share: error on {key}: could not read or write session", file=sys.stderr)
    shared = len(sessions) - len(report.skipped) - len(report.errored)
    print(f"share: {shared} sessions, {len(report.hits)} redactions -> {report.out_dir}")
    return 1 if (report.skipped or report.errored) else 0


# Per-verb help: (verb -> (verb-specific options, takes the content flags)).
#
# The dispatcher consults this BEFORE handing a verb its arguments, so `-h` can
# never reach code that does work. That single point is the fix, not ten
# scattered checks: on 2026-08-01 eight of the ten verbs had no check at all and
# `ccw sweep -h` performed a real sweep of 13,836 sessions. A per-verb guard is
# only ever as complete as whoever remembered to add it; this one is structural,
# and test_help_is_inert enumerates _VERBS so a new verb is covered on arrival.
_VERB_OPTIONS: dict[str, tuple[tuple[tuple[str, str], ...], bool]] = {
    "hook": ((("(stdin)", "a SessionEnd JSON payload on standard input"),), False),
    "sweep": (
        (
            ("--source DIR", "walk DIR instead of ~/.claude/projects"),
            ("--since DATE", "import only sessions from DATE onward (local day)"),
            ("--until DATE", "import only sessions up to DATE, inclusive"),
            ("--limit N", "consider at most N transcripts (exercise a slice)"),
            ("--dry-run", "name what a real run would import; writes NOTHING"),
            ("--ended", "only save sessions that ended without their hook; quick, for a timer"),
            ("--quiet", "stdout is one dated summary line; failures and exit code unaffected"),
        ),
        False,
    ),
    "render": (
        (
            ("--session s:<key>", "(re)project one stored session"),
            ("<path>", "render a transcript outside the store"),
            ("--out DIR", "ad-hoc destination (default: a temp dir, path printed)"),
            ("--open", "open the rendered page in your browser when done"),
        ),
        True,
    ),
    "build": (
        (
            ("--rebuild", "regenerate every file, not just changed ones"),
            ("--include-hidden", "also project warmup / no-summary sessions"),
        ),
        True,
    ),
    "migrate": (
        (
            ("<archive>", "one-shot import of a legacy archive directory"),
            ("--retire", "rename the source aside as _RETIRED_<date>_<name> when done"),
            ("--yes", "skip the typed confirmation --retire is gated behind"),
        ),
        False,
    ),
    "import": (
        (
            ("--from DIR", "walk DIR and adopt every session transcript under it"),
            ("--dry-run", "name what a real run would import; writes NOTHING"),
            ("--quiet", "no stdout; failures and the exit code are unaffected"),
        ),
        False,
    ),
    "relocate": (
        (
            ("<repo> --to <new-path>", "move / rename a project across the external world"),
            ("--apply", "execute the plan (DRY-RUN IS THE DEFAULT; DESIGN 11)"),
            ("--yes", "skip the typed confirmation --apply is gated behind"),
            ("--claim-ambiguous", "adopt references this scan could not attribute"),
        ),
        False,
    ),
    "project": ((("<subcommand>", _PROJECT_SUBCOMMANDS),), False),
    "share": (
        (
            ("s:<key> ...", "sessions to publish, by short hash"),
            ("--out DIR", "destination directory (required)"),
            ("--since DATE", "select by window instead of hashes (local calendar day)"),
            ("--until DATE", "window end, inclusive (local calendar day)"),
            ("--allow-findings", "publish secret-shaped content verbatim"),
            ("--zone NAME", "IANA zone for folder names (default: [archive_timezone])"),
            ("--EXPOSED", "open the unscrubbed-publish comparison gate"),
        ),
        False,
    ),
    "status": ((("(no options)", "recent captures, counts, store size, last errors"),), False),
    "doctor": ((("(no options)", "is capture working, and if not since when"),), False),
    "health": ((("(no options)", "asks the server; on the server, looks at its archive"),), False),
    "repair": (
        (("--quiet", "stdout is one dated summary line; failures and exit code unaffected"),),
        False,
    ),
    "reconcile": (
        (("(no options)", "list sessions on record as permanently unrecoverable"),),
        False,
    ),
    "verify": ((("(no options)", "re-hash objects and cross-check the catalog"),), False),
    "archive": (
        (
            ("--to DIR", "build the archive tree at DIR (required; never the warehouse)"),
            ("--verify", "check an existing tree instead of building; writes nothing"),
            ("--marked", "re-hash side files only in folders changed since the last check"),
            ("--zone NAME", "IANA zone for folder names (default: [archive_timezone])"),
            ("--rebuild", "regenerate every folder, not just changed ones"),
            ("--init", "mark DIR as the archive root for the zone, then stop"),
        ),
        # content=True: the archive is built by the same emitters as everything
        # else, so the same content flags govern it (R9). A tree whose rendering
        # ignored your configuration would be the one place it silently does not
        # apply.
        True,
    ),
    "list": (
        (("(no options)", "looks through the archive, and writes one file at its top"),),
        False,
    ),
    "holds": (
        (
            ("(no options)", "reads each file and its archived copy in full; writes NOTHING"),
            (
                "--allow-missing-owner-lines",
                "also yes when the file lacks only session-owner lines the archive has",
            ),
        ),
        False,
    ),
    "intake": (
        (("--at DIR", "the machine's folder on the server, the one that holds drop/ (required)"),),
        False,
    ),
    "compare": (
        (
            ("--mac DIR", "the archive the Mac writes, best a snapshot; only read (required)"),
            ("--server DIR", "the archive the server writes; only read (required)"),
            ("--at DIR", "the machine's folder on the server, for its receipts (required)"),
            ("--state DIR", "where the count of clean nights is kept (required)"),
            ("--zone NAME", "IANA zone both archives are marked with (default: the config's)"),
        ),
        False,
    ),
    "reindex": (
        (
            ("--from DIR", "the archive tree to read (default: [archive_root])"),
            ("--to DIR", "where to write catalog.sqlite (default: the warehouse root)"),
            ("--dry-run", "report what a rebuild would find; writes NOTHING"),
        ),
        False,
    ),
    "search": (
        (
            ("WORDS ...", "every word must appear (matched as plain words)"),
            ("--messages", "list matching messages instead of sessions"),
            ("--all", "include hidden sessions (warmups, empty starts)"),
            ("--machine NAME", "only hits from this machine's archive"),
            ("--project NAME", "only this project: a label equal to NAME or ending in -NAME"),
            ("--since DATE", "only sessions from DATE onward (local day)"),
            ("--until DATE", "only sessions up to DATE, inclusive"),
            ("--limit N", "show at most N hits (default 20)"),
            ("--fts", "read WORDS as raw SQLite FTS5 query syntax"),
            ("--update", "refresh the index from every [search.roots] root, then stop"),
            ("--rebuild", "with --update: read every folder again, not just changed ones"),
        ),
        False,
    ),
    "send": (
        (
            ("(no options)", "send what is new; does nothing without a [send] table"),
            ("--all", "read and list every file, not only new ones; at any time of day"),
            ("--dry-run", "counts only; contacts nothing and writes NOTHING"),
            ("--wait MINUTES", f"how long to ask for the receipt (default {sending.WAIT_MINUTES})"),
            ("--after-session", "what a session's end starts: sends, and does not wait"),
            ("(exit code)", "0 yes (or counted), 1 no, 2 off or wrong use, 3 cannot tell: a no"),
        ),
        False,
    ),
    "answer": (
        (("(no options)", "reads one question on stdin, as JSON; writes NOTHING"),),
        False,
    ),
    "version": ((("(no options)", "print the ccw version"),), False),
}


def _flag_spellings(spec: str) -> tuple[tuple[str, bool], ...]:
    """The flags one help SPEC accepts, as (name, takes_a_value).

    Specs are the human-readable strings the help already prints (`--source DIR`,
    `--EXPOSED`, `<repo> --to <new-path>`), so this reads them rather than keeping
    a second list that would drift. A `--flag` followed by a non-flag token takes
    a value; one followed by nothing, by another flag, or by `...` does not.
    """
    tokens = spec.split()
    found: list[tuple[str, bool]] = []
    for index, token in enumerate(tokens):
        if not token.startswith("--"):
            continue
        following = tokens[index + 1] if index + 1 < len(tokens) else None
        takes_value = following is not None and not following.startswith("-") and following != "..."
        found.append((token, takes_value))
    return tuple(found)


def _known_flags(verb: str) -> tuple[frozenset[str], frozenset[str]]:
    """(flags taking a value, flags taking none) for `verb`.

    Derived from the SAME tables `_verb_help` prints from, which is the whole
    point (R9): a flag added later is accepted the day it is added rather than
    the day someone remembers this function. It is the unknown-flag twin of
    test_help_is_inert reading its verb list off the help text.
    """
    specific, content = _VERB_OPTIONS[verb]
    takes_value: set[str] = {"--config"}
    bare: set[str] = {"--no-config", *_HELP_FLAGS}
    for spec, _blurb in specific:
        for flag, wants_value in _flag_spellings(spec):
            (takes_value if wants_value else bare).add(flag)
    if content:
        for stem, _key, _variant, _blurb in _CONTENT_BOOL_FLAGS:
            bare.update((f"--{stem}", f"--no-{stem}"))
        for stem, _key, _variant, _values, _blurb in _CONTENT_VALUE_FLAGS:
            takes_value.add(f"--{stem}")
    return frozenset(takes_value), frozenset(bare)


def _unknown_flag(verb: str, args: Sequence[str]) -> str | None:
    """The first argument that looks like a flag and is not one, else None.

    THE DEFECT THIS CLOSES, measured 2026-08-03: `ccw sweep --totally-bogus-flag`
    exited 0, created the warehouse and imported a session, because every verb's
    hand-rolled parser looked only for the options it wanted and ignored the
    rest. Four of the five verbs sampled did real work on a typo. That is the
    same class as the 2026-08-01 `-h` incident, and it gets the same structural
    answer: one check at the dispatcher, before any handler runs, driven by a
    table nobody has to remember to update.

    Only arguments beginning with `-` are judged; everything else is a positional
    the verb owns. A known value-taking flag consumes the token after it, so a
    value that happens to start with `-` is not read as a flag and the verb's own
    parser still gets to refuse it with its own message (R5).
    """
    if verb not in _VERB_OPTIONS:
        # Internal verbs (section 7, ruled 2026-07-24) are deliberately absent
        # from the help tables and are machine-invoked, never typed.
        return None
    takes_value, bare = _known_flags(verb)
    bare = bare | _REFUSED_FLAGS.get(verb, frozenset())
    index = 0
    while index < len(args):
        argument = args[index]
        if argument.startswith("-"):
            name, separator, _value = argument.partition("=")
            if name not in takes_value and name not in bare:
                return argument
            if name in takes_value and not separator:
                index += 1
        index += 1
    return None


def _verb_help_if_asked(verb: str, args: Sequence[str]) -> str | None:
    """The verb's help text when these args ask for it, else None."""
    if verb not in _VERB_OPTIONS or not _wants_help(args):
        return None
    specific, content = _VERB_OPTIONS[verb]
    return _verb_help(verb, specific, content=content)


def _log_mark_failures(config: Config | None = None) -> None:
    """Log every failed dirty-folder mark of this process to capture.jsonl
    (cc-warehouse #8701, F7). A logged one makes the next post-sweep build run
    the full check, so a lost mark costs time, never a stale manifest."""
    failures = archive.take_mark_failures()
    if not failures:
        return
    if config is None:
        try:
            config = load_config()
        except Exception as exc:  # noqa: BLE001 - the one place left to say it
            for failure in failures:
                print(f"ccw: dirty-folder mark failed, not logged ({exc}): {failure}",
                      file=sys.stderr)
            return
    for failure in failures:
        print(f"ccw: dirty-folder mark failed: {failure}", file=sys.stderr)
        notify.append_log(
            config,
            {
                "at": datetime.now(UTC).isoformat(),
                "status": archive.MARK_FAILED,
                "session": None,
                "project": None,
                "message": f"dirty-folder mark failed: {failure}",
                "elapsed_ms": None,
            },
        )


def _log_write_faults() -> None:
    """Log every damaged write and healed copy of this process (#13012), each with
    the time it was seen. On stderr too, which the scheduled jobs keep."""
    faults = store.take_write_faults()
    if not faults:
        return
    try:
        root = load_config().root
    except Exception:  # noqa: BLE001 - stderr below is the one place left to say it
        root = None
    for at, message in faults:
        print(f"ccw: {at} {message}", file=sys.stderr)
        if root is not None:
            notify.append_log_under(
                root,
                {
                    "at": at,
                    "status": "write-fault",
                    "session": None,
                    "project": None,
                    "message": message,
                    "elapsed_ms": None,
                },
            )


def main(argv: Sequence[str] | None = None) -> int:
    """Dispatch one ccw invocation; returns the process exit code."""
    try:
        return _dispatch(argv)
    finally:
        _log_mark_failures()
        _log_write_faults()


# Each verb that writes the archive or the catalogue, and when this call of it would
# (#11540, stage 3). A new verb that writes either goes in here, and
# test_every_verb_is_on_one_side_or_the_other asks which side it is on.
_WRITES: dict[str, Callable[[Sequence[str]], bool]] = {
    "sweep": lambda args: "--dry-run" not in args,
    "repair": lambda args: True,
    "archive": lambda args: "--verify" not in args,
    "list": lambda args: True,
    "build": lambda args: True,
    "migrate": lambda args: True,
    "import": lambda args: "--dry-run" not in args,
    "reindex": lambda args: "--dry-run" not in args,
    # `--open` shows a page of the server's, and a path is a render of its own.
    "render": lambda args: "--open" not in args
    and any(one.partition("=")[0] == "--session" for one in args),
    "relocate": lambda args: "--apply" in args,
    "project": lambda args: bool(args) and args[0] in ("rename", "move", "merge"),
}
# A timer starts these, so they end well: a job that fails each night is soon not read.
_JOBS = frozenset({"sweep", "repair", "archive", "list"})
# What a person could want done all the same, and where.
_ON_THE_SERVER = frozenset({"relocate", "project"})


def _refused_here(verb: str, args: Sequence[str]) -> int | None:
    """The exit code of a verb that would write, on a machine that only sends; None when
    it may run. One place, so no handler can forget it, and read from the machine's own
    config, so no `--config` can get round it."""
    writes = _WRITES.get(verb)
    if writes is None or not writes(args) or not load_config().send_only:
        return None
    said = "this machine only sends (send_only), and the server keeps the archive"
    if verb in _JOBS and "--init" not in args:
        print(f"{verb}: skipped: {said}")
        return 0
    where = "; run it on the server" if verb in _ON_THE_SERVER else ""
    print(f"Error: {said}{where}", file=sys.stderr)
    return 2


def _dispatch(argv: Sequence[str] | None = None) -> int:
    """The body of `main`: one verb, chosen from `argv`."""
    args = list(argv) if argv is not None else sys.argv[1:]
    verb = args[0] if args else None
    if verb is None:
        return _bare()
    if verb in _VERSION_FLAGS:
        return _print_version()
    if verb in _HELP_FLAGS:
        print(_usage())
        return 0
    # Help BEFORE dispatch: no verb handler ever sees `-h`, so none of them can
    # act on it. Placed here rather than in each handler because completeness is
    # the whole property being bought.
    helped = _verb_help_if_asked(verb, args[1:])
    if helped is not None:
        print(helped)
        return 0
    # Unknown flags BEFORE dispatch, for exactly the same reason and one level
    # further: a handler that never sees an unrecognised option cannot act on a
    # typo. `ccw sweep --dry-runn` would otherwise perform the live sweep the
    # flag exists to rehearse (ticket 23, 2026-08-03).
    offender = _unknown_flag(verb, args[1:])
    if offender is not None:
        print(f"Error: unrecognised option {offender!r} for {verb!r}", file=sys.stderr)
        print(f"run 'ccw {verb} -h' for a verb's options", file=sys.stderr)
        return 2
    refused = _refused_here(verb, args[1:])
    if refused is not None:
        return refused
    # `version` is dispatched here rather than beside `-v` above so that it, too,
    # passes the unknown-flag check; the leading-flag forms cannot carry options.
    if verb == "version":
        return _print_version()
    if verb == "hook":
        return _run_hook()
    if verb == "notify":
        return _run_notify(args)
    if verb == "companions":
        return _run_companions(args)
    if verb == "sweep":
        return _run_sweep(args)
    if verb == "build":
        return _run_build(args)
    if verb == "render":
        return _run_render(args)
    if verb == "project":
        return _run_project(args)
    if verb == "migrate":
        return _run_migrate(args)
    if verb == "import":
        return _run_import(args)
    if verb == "status":
        return _run_status()
    if verb == "doctor":
        return _run_doctor()
    if verb == "health":
        return _run_health(args[1:])
    if verb == "repair":
        return _run_repair(args[1:])
    if verb == "reconcile":
        return _run_reconcile()
    if verb == "verify":
        return _run_verify()
    if verb == "archive":
        return _run_archive(args)
    if verb == "list":
        return _run_list()
    if verb == "holds":
        return _run_holds(args)
    if verb == "intake":
        return _run_intake(args)
    if verb == "compare":
        return _run_compare(args)
    if verb == "reindex":
        return _run_reindex(args)
    if verb == "share":
        return _run_share(args)
    if verb == "relocate":
        return _run_relocate(args)
    if verb == "search":
        return _run_search(args[1:])
    if verb == "send":
        return _run_send(args[1:])
    if verb == "answer":
        return _run_answer(args[1:])
    # Unknown leading arg: a usage error, never a default-verb dispatch
    # (SPEC 2 DROP; test_unknown_verb_is_a_usage_error_not_a_dispatch).
    print(f"Error: unknown verb {verb!r}", file=sys.stderr)
    print(_usage(), file=sys.stderr)
    return 2
