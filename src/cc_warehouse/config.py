"""Configuration layering (DESIGN section 8), lowest to highest precedence:

built-in defaults -> XDG file -> data-root file -> [project.<id>] sections ->
CCW_* environment variables -> CLI flags. Slice 13.

The TOML key map is frozen (Phase 2, expanded 2026-07-23 with the principal for the
render toggles): top-level `root`, `archive_root`, `archive_timezone`,
`keep_projections`, `keep_objects`, `share_away_days` (2026-11-28),
`archive_subagents`, `archive_tool_results`,
`archive_file_history` and `archive_history_prompts` (the `archive_*` keys were
missing from this list entirely until 2026-09-08, ticket 38), and `extra_sources`
(W-20261015-A01, 2026-10-15);
[notify] voice_url voice_id open_folder desktop_alerts;
[render] breadcrumbs reminders_full reminders_compact subagents attachments commands
extras tool_output, plus the v1.1 per-variant matrix keys (2026-08-01) subagents_compact
attachments_compact commands_compact extras_compact tool_output_compact,
subagent_projections (ticket 28.11, 2026-09-09), and the
chrome keys html_width html_font html_turns details html_dates, the
truncation cap tool_output_max_chars, and thinking_withheld (ticket 20, 2026-08-02);
[share] redact_patterns; [relocate] roots; [import] inbox;
[send] to key port key_provider not_between (#11540, 2026-12-26);
[ask] to key port key_provider machine view (#11540, 2027-01-01);
[[notify.webhook]] name url events template; [project.<id>.<table>] overrides.
"""

import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import time
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ENV_PREFIX = "CCW_"
ENV_VARS = (
    "CCW_ROOT",
    "CCW_SKIP_HOOK",
    "CCW_VOICE_URL",
    "CCW_VOICE_ID",
    "CCW_OPEN_FOLDER",
    "CCW_WEBHOOKS",
    "CCW_DESKTOP_ALERTS",
)

_DEFAULT_ROOT_NAME = "cc-warehouse-data"

# The HTML chrome keys and the WORDS each accepts (DESIGN 15 entry 2026-08-01,
# block 2). Config is a human surface, so the values are words and never the
# DOM's s/m/l letters; `--html-width l` is the mistake that decision exists to
# catch. This module owns the frozen key map, so it owns the legal values too -
# the CLI validates against this same table rather than keeping its own copy,
# because two lists of legal words would eventually disagree.
CHROME_KEYS: dict[str, tuple[tuple[str, ...], str, str]] = {
    "html_width": (("small", "medium", "large"), "large", "page width a fresh browser opens at"),
    "html_font": (("small", "medium", "large"), "small", "text size a fresh browser opens at"),
    "html_turns": (("expanded", "collapsed"), "expanded", "whether turns start folded"),
    "details": (("closed", "open"), "closed", "whether <details> blocks start open (md too)"),
    "html_dates": (("local", "iso"), "local", "timestamps in the reader's zone, or raw ISO"),
}


# Content keys whose value is a WORD rather than a bool (ticket 20). Kept in a
# table of their own rather than added to CHROME_KEYS: chrome keys are initial
# states a reader can click away, this one decides what is on the page at all,
# and slice 16 already proved the hard way that filing a setting under the wrong
# heading tells the reader the opposite of the truth.
THINKING_KEY = "thinking_withheld"

CONTENT_WORD_KEYS: dict[str, tuple[tuple[str, ...], str, str]] = {
    THINKING_KEY: (
        ("caption", "marker", "off"),
        "caption",
        "thinking blocks Claude Code left empty: fold the count into the phase"
        " caption, one marker line each, or nothing",
    ),
}

# Every word-valued render key, for VALIDATION only. Group membership stays with
# the CLI's own table, which is what decides the heading a flag prints under.
WORD_KEYS: dict[str, tuple[tuple[str, ...], str, str]] = {**CHROME_KEYS, **CONTENT_WORD_KEYS}


CAP_KEY = "tool_output_max_chars"


def cap_problem(value: str) -> str | None:
    """The error message for an illegal truncation cap, or None when it is legal.

    0 is legal and means OFF, which is also the default. Negative is not: it has
    no reading, and silently treating it as off would hide a typo in the one
    setting whose whole job is to remove content.
    """
    try:
        number = int(value)
    except (TypeError, ValueError):
        return f"[render].{CAP_KEY} must be a whole number of characters, not {value!r}"
    if number < 0:
        return f"[render].{CAP_KEY} must not be negative, got {number}"
    return None


def word_problem(key: str, value: str) -> str | None:
    """The error message for an illegal word-valued render key, or None.

    One implementation for every such key (R9). Ticket 20 added the second
    family; a second validator would have been a second place for the legal
    words to drift from the loader's.
    """
    allowed, _default, _blurb = WORD_KEYS[key]
    if value in allowed:
        return None
    return f"[render].{key} must be one of {'|'.join(allowed)}, not {value!r}"


def chrome_problem(key: str, value: str) -> str | None:
    """The error message for an illegal chrome value, or None when it is legal.

    A named entry point into word_problem, kept because the chrome keys are a
    contract-named family (DESIGN 15 block 2) and callers that mean CHROME
    should say so.
    """
    return word_problem(key, value)


@dataclass(frozen=True)
class WebhookSink:
    name: str
    url: str
    events: tuple[str, ...] = ("ok", "error")
    template: str | None = None


@dataclass(frozen=True)
class SearchRoot:
    """One machine's archive root for `ccw search` (#8549, DESIGN 15 2026-12-10).

    `machine` is the name every hit from this root is printed with. `mount` is an
    optional share URL `ccw search --update` mounts when the root is not there,
    and unmounts again afterwards; it lives only in the operator's own config."""

    machine: str
    path: Path
    mount: str | None = None


@dataclass(frozen=True)
class SendTarget:
    """The server `ccw send` sends to (#11540, `[send]`), and the key that opens it."""

    to: str
    key: Path
    port: int | None = None
    # A key in a Mac's Secure Enclave needs the library that reaches it named.
    key_provider: str | None = None
    # When no send may run unless a person typed `--all`; local time, end not included.
    not_between: tuple[time, time] | None = None

    def quiet_at(self, at: time) -> bool:
        if self.not_between is None:
            return False
        start, end = self.not_between
        return start <= at < end if start < end else at >= start or at < end


@dataclass(frozen=True)
class Config:
    root: Path
    skip_hook: bool = False
    # The zone the archive folder name is rendered in (ticket 19, DESIGN 15
    # 2026-08-02). PINNED here rather than read from the machine so the same
    # session yields the same folder name on any machine forever, which is what
    # makes the migration idempotent. UTC is the default because it is the one
    # zone that is correct everywhere and never surprises; an operator who wants
    # their own wall clock sets it.
    archive_timezone: str = "UTC"
    # Where the archive-first tree lives, if the operator wants one kept CURRENT
    # (ticket 19, slice 19i). None means the capture path behaves exactly as it
    # did before the slice landed, which is what lets this ship against a live
    # warehouse without risking it. Set it and the hook's own render child
    # writes the archive folder beside the projection it already writes, so both
    # trees stay current until the swap and the swap stays a decision rather
    # than a leap.
    archive_root: Path | None = None
    # Whether the OLD `projections/` tree is still written (ticket 19, slice 19j).
    # True by default, so nothing moves for a warehouse that says nothing. Set
    # false once the archive is proven and `projections/` is retired: without it
    # a retired tree regrows one folder per session while LOOKING retired,
    # because the capture path and `ccw build` both write there.
    #
    # REFUSED when there is no archive_root, because that combination renders
    # NOWHERE and would silently turn a working warehouse into one that captures
    # sessions and produces nothing readable. The refusal is recorded, not
    # obeyed (R5, F6).
    keep_projections: bool = True
    # Whether the content-addressed vault is still written (ticket 19, slice
    # 19m). True by default. Set false once the archive is the only home the
    # session needs, which is the last of the duplication the archive-first
    # redesign set out to remove.
    #
    # It carries a consequence keep_projections did not: with no vault behind
    # it, an archive write failure at capture becomes FATAL rather than
    # survivable, because a swallowed one would mean the hook reporting success
    # while nothing holds the session.
    keep_objects: bool = True
    # How long a machine whose share is mounted only for its sweep may go with
    # no sweep writing the share before `ccw doctor`'s `archive root` line FAILs
    # (2026-11-28, Network_Plan's every-machine design, item 5). Between sweeps
    # such a machine refuses its empty mount point and keeps each session in the
    # vault, which is "share away", not broken. 3 days is two missed daily
    # sweeps of slack; a laptop that waits at home while its owner travels sets
    # a longer one. A whole number of days, at least 1.
    share_away_days: int = 3
    # Whether sub-agent transcripts are archived AT ALL (ticket 21d). One switch
    # for one thing: it governs the sweep's walk AND the capture path, because a
    # key that turned them off in one and on in the other would be a setting
    # nobody could reason about. SPEC section 8
    # said agent-* are skipped by the default sweep, and sweep.py has carried a
    # note since slice 5 that "a config opt-in to include them lands with slice
    # 13" - never built. It exists now and DEFAULTS ON, because the premise
    # changed: ~/.claude is being cleared, so anything a sweep declines to take
    # is destroyed rather than deferred.
    archive_subagents: bool = True
    # Whether the OTHER sidecar folders are archived (ticket 38): `tool-results/`
    # and `workflows/`. One switch for both, and for the hook AND the sweep alike,
    # for the reason `archive_subagents` states above: a key that turned them off
    # in one place and on in another would be a setting nobody could reason about.
    # DEFAULTS ON. 65.4 MB of the live corpus's tool-results exists in no JSONL,
    # so anything not copied is a copy that does not exist anywhere else.
    archive_tool_results: bool = True
    # Whether the stores keyed by SESSION ID rather than by location are archived
    # (ticket 39): `~/.claude/file-history/<uuid>/` and `~/.claude/todos/`. One
    # switch for both, and for the hook and the sweep alike, for the reason the two
    # keys above give. DEFAULTS ON, and the number behind that is not close:
    # 929,845,225 bytes measured 2026-09-08, of which a sampled 23 snapshots
    # appeared in their own session's transcript zero times.
    archive_file_history: bool = True
    # Whether the combined `~/.claude/history.jsonl` pass runs at all (ticket
    # 39f): 39c's whole-file content-addressed snapshot, 39d's per-session
    # `prompts.jsonl` split, and 39e's paste-cache gather, all one pass inside
    # `sweep._process_history`/`_plan_history`. Named for the plan's original
    # scope ("prompts") even though the merged pass now does more than split
    # prompts - see CLAUDE.md's ticket 39 paragraph for the naming note. DEFAULTS
    # ON, same reasoning as `archive_file_history` above.
    archive_history_prompts: bool = True
    # Whether each project's Claude Code memory (`~/.claude/projects/<dir>/memory/`)
    # is kept in the archive, under `<label>/_memory/` (latest) and
    # `<label>/_memory-history/` (every version). Added 2026-11-02 on the
    # principal's ruling: 1,200 files across 43 projects had no other copy.
    # DEFAULTS ON, same reasoning as the keys above.
    archive_project_memory: bool = True
    # More Claude Code projects folders a plain `ccw sweep` walks after
    # `~/.claude/projects` (W-20261015-A01, Gavin's ruling 2026-10-15). A second
    # Claude home (`CLAUDE_CONFIG_DIR`, e.g. `~/.claude_v2`) writes its own
    # `projects/`, which the nightly sweep never saw: 59 sessions had no archived
    # copy until a hand-run `--source`. An explicit `--source` still means only
    # that folder. Each folder's own home (its parent) supplies its history and
    # file-history, exactly as `--source` already does.
    extra_sources: tuple[Path, ...] = ()
    voice_url: str | None = None
    voice_id: str | None = None
    open_folder: bool = False
    # Whether a NEW unarchived sibling raises a desktop notification (ticket 38,
    # ruling (e)). DEFAULTS ON: an attention sink that defaults off is the F6
    # shape this project exists to remove - it parses, it is tested, and it does
    # nothing at all for anyone who did not already know to switch it on. It
    # cannot nag, because the alert fires only when the notice file CHANGES to a
    # non-empty set, at most once per new anomaly.
    desktop_alerts: bool = True
    webhooks: tuple[WebhookSink, ...] = ()
    render_breadcrumbs: bool = False
    render_reminders_full: str = "collapse"
    render_reminders_compact: str = "strip"
    # Group A render toggles (frozen-map expansion 2026-07-23). All default ON.
    render_subagents: bool = True
    render_attachments: bool = True
    render_commands: bool = True
    render_extras: bool = True
    render_tool_output: bool = True
    # The per-VARIANT matrix keys (frozen-map expansion 2026-08-01, DESIGN 15
    # entry block 1). Flat keys in [render], never a sub-table: a sub-table
    # replaces wholesale at level two and would silently break section 8's
    # key-by-key promise (shared rule a). All default OFF, so an empty config
    # renders byte-identical output before and after v1.1 (shared rule b).
    render_subagents_compact: bool = False
    render_attachments_compact: bool = False
    render_commands_compact: bool = False
    render_extras_compact: bool = False
    render_tool_output_compact: bool = False
    # Ticket 28.11: whether an archived sub-agent ALSO gets its own transcript.md/
    # transcript.compact.md/conversation.html/conversation.compact.html, the same
    # four files a session gets, written beside its own agent-<id>.jsonl. A
    # DIFFERENT QUESTION from `render_subagents` above, which governs an inline
    # summary INSIDE the PARENT session's own markdown -- this is about the
    # sub-agent's own transcript being independently readable at all. DEFAULTS
    # OFF: `archive.write_subagent`'s long-standing behaviour ("sub-agents are
    # archived, not rendered") is the default the principal set, and this key
    # only extends it for whoever opts in, matching v1.1's own "empty config
    # renders byte-identical output" rule for anything that adds output nobody
    # asked for.
    render_subagent_projections: bool = False
    # HTML chrome initial states (block 2). Variant-agnostic by contract, so
    # there is deliberately no `_full` or `_compact` sibling for any of them.
    render_html_width: str = "large"
    render_html_font: str = "small"
    render_html_turns: str = "expanded"
    render_details: str = "closed"
    render_html_dates: str = "local"
    # What the projections do about thinking blocks Claude Code left empty
    # (ticket 20, principal ruling 2026-08-02). `caption` is the default and
    # adds no lines to any file; `marker` gives one line per block; `off` shows
    # nothing. The manifest counts them at every position, because display is a
    # choice and the count is a fact.
    render_thinking_withheld: str = "caption"
    # Opt-in truncation cap (block 3). 0 is OFF and is the default.
    render_tool_output_max_chars: int = 0
    redact_patterns: tuple[str, ...] = ()
    relocate_roots: tuple[Path, ...] = ()
    inbox: Path | None = None
    # `[search.roots.<machine>]` tables, in file order (#8549). Empty means "this
    # machine's own archive_root, named by its host name", decided in search.py.
    search_roots: tuple[SearchRoot, ...] = ()
    # Where `ccw send` sends. None is off, the default: then nothing is ever sent.
    send: SendTarget | None = None
    # This machine only sends: it writes no archive and no catalogue (#11540, stage 3).
    send_only: bool = False
    # Why `send_only` is there and not obeyed; it is in config_errors too.
    send_only_problem: str | None = None
    # Why a `[send]` table that is there cannot be used; it is in config_errors too.
    send_problem: str | None = None
    # The server that answers `ccw status` and `ccw search` (#11540, `[ask]`). None is
    # off, the default: then this machine answers, as it always did.
    ask: SendTarget | None = None
    ask_problem: str | None = None
    # Which of `[search.roots]` is the server's to search, when there are several.
    ask_machine: str | None = None
    # Where the read-only view of the server's archive is mounted, for share and pages.
    ask_view: Path | None = None
    # A config file is there and could not be read: whether it had `[send]` is unknown.
    files_unread: bool = False
    # Config files that EXIST but could not be read or parsed, and key-shape problems.
    # load_config stays best-effort (R5) so a capture never fails on a broken config;
    # apply-class commands consult this and refuse rather than treat a typo as "nothing
    # to do" while they mutate the external world (ticket 12b finding 5).
    config_errors: tuple[str, ...] = ()


def _read_toml(path: Path) -> tuple[dict[str, object], str | None]:
    """Parse one config.toml (stdlib tomllib). Returns (data, problem).

    A MISSING file is not a problem: both config files are optional. A file that EXISTS
    but cannot be read or parsed is one, and that problem now travels with the data
    instead of being swallowed.

    Two callers need opposite policies from one parser (R9/F8). `load_config` stays
    best-effort and always returns a usable Config, because a broken config file must
    never stop a capture from storing a session (R5). An apply-class command consults
    `Config.config_errors` and REFUSES, because for those a typo that silently means
    "nothing to do" leaves a half-repaired world (ticket 12b finding 5).
    """
    try:
        with open(path, "rb") as fh:
            return cast(dict[str, object], tomllib.load(fh)), None
    except FileNotFoundError:
        return {}, None
    except OSError as exc:
        return {}, f"{path} is unreadable: {exc}"
    except tomllib.TOMLDecodeError as exc:
        return {}, f"{path} is malformed: {exc}"


def _table(data: Mapping[str, object], name: str) -> dict[str, object]:
    value = data.get(name)
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def _merge(base: Mapping[str, object], overlay: Mapping[str, object]) -> dict[str, object]:
    """Overlay one config mapping onto another KEY BY KEY (DESIGN section 8): a
    table present in both merges field by field, so the data-root file changes
    only the keys it names and leaves the rest of the XDG table intact."""
    out: dict[str, object] = dict(base)
    for key, value in overlay.items():
        current = out.get(key)
        if isinstance(value, dict) and isinstance(current, dict):
            merged = dict(cast(dict[str, object], current))
            merged.update(cast(dict[str, object], value))
            out[key] = merged
        else:
            out[key] = value
    return out


def _apply_project(data: dict[str, object], project_id: int | None) -> dict[str, object]:
    """Overlay the [project.<id>.<table>] sections onto the top-level tables.
    Keyed by the STABLE registry id, never a label (R3)."""
    if project_id is None:
        return data
    projects = _table(data, "project")
    scoped = projects.get(str(project_id))
    if not isinstance(scoped, dict):
        return data
    out = dict(data)
    for table_name, table_val in cast(dict[str, object], scoped).items():
        if isinstance(table_val, dict):
            out[table_name] = _merge(_table(out, table_name), cast(dict[str, object], table_val))
    return out


def _webhooks_from_config(data: Mapping[str, object]) -> tuple[WebhookSink, ...]:
    """Parse [[notify.webhook]] entries from the merged config (DESIGN section 12).
    Each sink's `events` defaults to ("ok", "error")."""
    hooks_raw = _table(data, "notify").get("webhook")
    if not isinstance(hooks_raw, list):
        return ()
    sinks: list[WebhookSink] = []
    for entry_raw in cast(list[object], hooks_raw):
        if not isinstance(entry_raw, dict):
            continue
        entry = cast(dict[str, object], entry_raw)
        name = entry.get("name")
        url = entry.get("url")
        if not isinstance(name, str) or not isinstance(url, str):
            continue
        events_field = entry.get("events")
        if isinstance(events_field, list):
            events = tuple(str(item) for item in cast(list[object], events_field))
        else:
            events = ("ok", "error")
        template_field = entry.get("template")
        template = template_field if isinstance(template_field, str) else None
        sinks.append(WebhookSink(name=name, url=url, events=events, template=template))
    return tuple(sinks)


def _bool(value: object, default: bool) -> bool:
    return value if isinstance(value, bool) else default


def _str_or_none(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _flag_bool(flags: Mapping[str, str], key: str, current: bool) -> bool:
    """A flag value ('1'/'true'/'0'/'false') overriding the config-derived value."""
    raw = flags.get(key)
    if raw is None:
        return current
    return raw.lower() in ("1", "true", "yes", "on")


def _chrome(
    render: Mapping[str, object],
    flags: Mapping[str, str],
    key: str,
    problems: list[str],
) -> str:
    """One chrome key, file tier then flag tier, with the value CHECKED at each.

    An illegal value never silently becomes the default: it is recorded in
    `config_errors` and the default is kept. That split is deliberate - a
    config-file typo must not stop a capture from storing a session (R5), so
    load_config records rather than raises, while the CLI validates its own flags
    up front and refuses as a usage error before any work begins.
    """
    _allowed, default, _blurb = WORD_KEYS[key]
    value = default
    for tier in (render.get(key), flags.get(key)):
        if tier is None:
            continue
        text = str(tier)
        problem = word_problem(key, text)
        if problem is not None:
            problems.append(problem)
            continue
        value = text
    return value


def layout_problem(archive_root: Path, warehouse_root: Path) -> str | None:
    """Why `archive_root` may not be used beside `warehouse_root`, or None
    (W-20260929-A101).

    The two must not contain each other in EITHER direction. `ccw build`
    deletes whatever it did not expect under `<root>/projections/` (R4 allows it
    there and nowhere else), so an archive at or inside the warehouse root can
    have archived sessions deleted; and a warehouse inside the archive is walked
    as if its directories were project labels. Paths are compared resolved, so a
    symlink or a `..` cannot hide the overlap. Never raises: a path that cannot
    be resolved is compared as written.
    """
    def resolved(path: Path) -> Path:
        try:
            return path.expanduser().resolve()
        except (OSError, RuntimeError):
            return path.expanduser().absolute()

    archive_at, warehouse_at = resolved(archive_root), resolved(warehouse_root)
    if archive_at.is_relative_to(warehouse_at) or warehouse_at.is_relative_to(archive_at):
        return (
            f"archive_root {archive_root} overlaps the warehouse root {warehouse_root};"
            " they must not contain each other (ccw build prunes under the warehouse"
            " root's projections/, so archived sessions there can be deleted). Move"
            " archive_root outside the warehouse root"
        )
    return None


def _share_away_days(merged: Mapping[str, object], problems: list[str]) -> int:
    """`share_away_days`: a whole number of days, at least 1. An illegal value
    is recorded and the default kept (R5), so a typo can never stop a capture."""
    raw = merged.get("share_away_days")
    if raw is None:
        return 3
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        problems.append(
            f"share_away_days must be a whole number of days, at least 1, not {raw!r};"
            " using 3"
        )
        return 3
    return raw


def _keep_objects(merged: Mapping[str, object], problems: list[str]) -> bool:
    """Whether the content-addressed vault is still written (slice 19m).

    Same shape as _keep_projections and the same refusal: no vault AND no
    archive is a capture with nowhere to put anything, so the setting is ignored
    and the contradiction recorded rather than obeyed (R5, F6).
    """
    if _bool(merged.get("keep_objects"), True):
        return True
    if not _str_or_none(merged.get("archive_root")):
        problems.append(
            "keep_objects = false needs archive_root, or a capture would have"
            " nowhere to store the payload; keeping objects"
        )
        return True
    return False


def _send_only(
    merged: Mapping[str, object], target: SendTarget | None
) -> tuple[bool, str | None]:
    """Whether this machine only sends, and why not when the config says it should
    (#11540, stage 3). Without a `[send]` table that can be used, a session would be
    neither archived nor sent, so the setting is then refused. A wrong `[ask]` does not
    refuse it: that would start a second writer on an old archive."""
    raw = merged.get("send_only")
    if raw is None or raw is False:
        return False, None
    if raw is not True:
        return False, f"send_only must be true or false, not {raw!r}"
    if target is None:
        return False, "send_only needs a [send] table that can be used"
    return True, None


def _keep_projections(merged: Mapping[str, object], problems: list[str]) -> bool:
    """Whether the old projections tree is still written (slice 19j).

    Refuses the one combination that renders NOWHERE. `keep_projections = false`
    without an `archive_root` would leave a warehouse that stores sessions and
    produces nothing readable, and it would do so silently, one capture at a
    time. R5 says the conservative branch is the default and F6 says the refusal
    must not be silent, so the setting is ignored AND recorded.
    """
    if _bool(merged.get("keep_projections"), True):
        return True
    if not _str_or_none(merged.get("archive_root")):
        problems.append(
            "keep_projections = false needs archive_root, or nothing would be"
            " rendered anywhere; keeping projections"
        )
        return True
    return False


def _archive_timezone(merged: Mapping[str, object], problems: list[str]) -> str:
    """The pinned archive zone, validated against the IANA database.

    A zone name that zoneinfo cannot resolve is RECORDED and the default kept,
    never raised: load_config runs inside `ccw hook`, and a typo in a config
    file must not be able to stop a session being stored (R5).
    """
    value = _str_or_none(merged.get("archive_timezone"))
    if value is None:
        return "UTC"
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        problems.append(f"archive_timezone is not a known zone: {value!r}")
        return "UTC"
    return value


def _cap(
    render: Mapping[str, object],
    flags: Mapping[str, str],
    problems: list[str],
) -> int:
    """The truncation cap, file tier then flag tier, checked at each.

    Same split as the chrome keys: an illegal value is RECORDED and the default
    kept, because load_config must never be able to stop a capture (R5), while
    the CLI refuses its own flags up front as a usage error.
    """
    value = 0
    for tier in (render.get(CAP_KEY), flags.get(CAP_KEY)):
        if tier is None:
            continue
        text = str(tier)
        problem = cap_problem(text)
        if problem is not None:
            problems.append(problem)
            continue
        value = int(text)
    return value


def load_config(
    *,
    xdg_config_home: Path | None = None,
    env: Mapping[str, str] | None = None,
    flags: Mapping[str, str] | None = None,
    project_id: int | None = None,
    no_config: bool = False,
    config_path: Path | None = None,
) -> Config:
    """Resolve the effective Config for one invocation (DESIGN section 8).

    Precedence, lowest to highest: built-in defaults -> XDG file -> data-root
    file -> [project.<id>] -> CCW_* env -> CLI flags. Honors NO legacy
    TRANSCRIPT_* name. `no_config` ignores both config files (defaults + env +
    flags only); `config_path` reads one named file INSTEAD of the two normal
    ones. When no env mapping is passed the process environment is read.
    """
    resolved_env = env if env is not None else os.environ
    flag_map = flags or {}
    home = resolved_env.get("HOME") or str(Path.home())

    # --- config files (skipped by --no-config; replaced by --config PATH) ---
    problems: list[str] = []
    if no_config:
        file_data: dict[str, object] = {}
    elif config_path is not None:
        file_data, problem = _read_toml(config_path)
        if problem:
            problems.append(problem)
    else:
        xdg_dir = xdg_config_home or Path(
            resolved_env.get("XDG_CONFIG_HOME") or (Path(home) / ".config")
        )
        xdg_data, problem = _read_toml(xdg_dir / "cc-warehouse" / "config.toml")
        if problem:
            problems.append(problem)
        # root must be known before the data-root file (it lives inside root),
        # so resolve it from xdg/env/flags first, then read <root>/config.toml.
        root_probe = _resolve_root(home, xdg_data, resolved_env, flag_map)
        data_root_data, problem = _read_toml(root_probe / "config.toml")
        if problem:
            problems.append(problem)
        file_data = _merge(xdg_data, data_root_data)
    files_unread = bool(problems)

    merged = _apply_project(file_data, project_id)
    root = _resolve_root(home, merged, resolved_env, flag_map)

    notify = _table(merged, "notify")
    render = _table(merged, "render")
    share = _table(merged, "share")
    relocate = _table(merged, "relocate")
    imp = _table(merged, "import")

    voice_url = _str_or_none(notify.get("voice_url"))
    voice_id = _str_or_none(notify.get("voice_id"))
    open_folder = _bool(notify.get("open_folder"), False)
    desktop_alerts = _bool(notify.get("desktop_alerts"), True)
    if "CCW_VOICE_URL" in resolved_env:
        voice_url = _str_or_none(resolved_env["CCW_VOICE_URL"])
    if "CCW_VOICE_ID" in resolved_env:
        voice_id = _str_or_none(resolved_env["CCW_VOICE_ID"])
    if "CCW_OPEN_FOLDER" in resolved_env:
        open_folder = resolved_env["CCW_OPEN_FOLDER"] == "1"
    if "CCW_DESKTOP_ALERTS" in resolved_env:
        desktop_alerts = resolved_env["CCW_DESKTOP_ALERTS"] == "1"
    voice_url = _str_or_none(flag_map.get("voice_url")) or voice_url

    redact_patterns = tuple(
        str(p) for p in cast(list[object], share.get("redact_patterns", []))
        if isinstance(share.get("redact_patterns"), list)
    )
    # A typo of the right TYPE is still a typo: `roots = "path"` must not silently mean
    # "no roots" to a command that mutates the external world on the strength of it.
    # Key-shape validation belongs here because this module owns the frozen key map.
    roots_raw = relocate.get("roots")
    if roots_raw is not None and not isinstance(roots_raw, list):
        problems.append("[relocate].roots is not a list")
    relocate_roots = tuple(
        Path(str(p)) for p in cast(list[object], relocate.get("roots", []))
        if isinstance(relocate.get("roots"), list)
    )
    # Same rule as `[relocate].roots`: a bare string must not silently mean "none".
    extra_raw = merged.get("extra_sources")
    if extra_raw is not None and not isinstance(extra_raw, list):
        problems.append("extra_sources is not a list")
    extra_sources = (
        tuple(Path(str(p)).expanduser() for p in cast(list[object], extra_raw))
        if isinstance(extra_raw, list)
        else ()
    )
    inbox_raw = _str_or_none(imp.get("inbox"))
    archive_raw = _str_or_none(merged.get("archive_root"))
    archive_root = Path(archive_raw).expanduser() if archive_raw else None
    # Recorded here so relocate (which refuses on any config error) and anyone
    # reading config_errors sees it; every writer refuses it through
    # archive.root_problem, which calls the same function (R9).
    if archive_root is not None and (overlap := layout_problem(archive_root, root)):
        problems.append(overlap)

    target, send_problem = _ssh_target(merged, "send", _SEND_KEYS)
    if send_problem is not None:
        problems.append(send_problem)
    asked, ask_problem = _ssh_target(merged, "ask", _ASK_KEYS)
    send_only, send_only_problem = _send_only(merged, target)
    if send_only_problem is not None:
        problems.append(send_only_problem)
    search_roots = _search_roots(merged, problems)
    ask_machine: str | None = None
    ask_view: Path | None = None
    if asked is not None:
        ask_machine, ask_view, ask_problem = _ask_places(merged, search_roots)
        asked = asked if ask_problem is None else None
    elif send_only and ask_problem is None:
        # Its own catalogue stopped, so an answer from it would look right and be old.
        ask_problem = "send_only needs an [ask] table, to ask the server what it holds"
    if ask_problem is not None:
        problems.append(ask_problem)

    return Config(
        root=root,
        # Top-level like `root`, because it is a property of the WAREHOUSE
        # layout and not of rendering. An unknown zone is recorded and the
        # default kept (R5): a bad zone in a config file must never be able to
        # stop a capture from storing a session.
        archive_timezone=_archive_timezone(merged, problems),
        archive_root=archive_root,
        keep_projections=_keep_projections(merged, problems),
        keep_objects=_keep_objects(merged, problems),
        share_away_days=_share_away_days(merged, problems),
        archive_subagents=_bool(merged.get("archive_subagents"), True),
        archive_tool_results=_bool(merged.get("archive_tool_results"), True),
        archive_file_history=_bool(merged.get("archive_file_history"), True),
        archive_history_prompts=_bool(merged.get("archive_history_prompts"), True),
        archive_project_memory=_bool(merged.get("archive_project_memory"), True),
        extra_sources=extra_sources,
        skip_hook=resolved_env.get("CCW_SKIP_HOOK") == "1",
        voice_url=voice_url,
        voice_id=voice_id,
        open_folder=open_folder,
        desktop_alerts=desktop_alerts,
        webhooks=_webhooks_from_config(merged),
        render_breadcrumbs=_flag_bool(
            flag_map, "breadcrumbs", _bool(render.get("breadcrumbs"), False)
        ),
        render_reminders_full=_str_or_none(flag_map.get("reminders"))
        or _str_or_none(render.get("reminders_full"))
        or "collapse",
        render_reminders_compact=_str_or_none(flag_map.get("reminders_compact"))
        or _str_or_none(render.get("reminders_compact"))
        or "strip",
        render_subagents=_flag_bool(
            flag_map, "subagents", _bool(render.get("subagents"), True)
        ),
        render_attachments=_flag_bool(
            flag_map, "attachments", _bool(render.get("attachments"), True)
        ),
        render_commands=_flag_bool(
            flag_map, "commands", _bool(render.get("commands"), True)
        ),
        render_extras=_flag_bool(flag_map, "extras", _bool(render.get("extras"), True)),
        render_tool_output=_flag_bool(
            flag_map, "tool_output", _bool(render.get("tool_output"), True)
        ),
        # Same layering path as their unsuffixed siblings, only the default flips:
        # the full-variant toggles default ON, the `_compact` ones default OFF.
        render_subagents_compact=_flag_bool(
            flag_map, "subagents_compact", _bool(render.get("subagents_compact"), False)
        ),
        render_attachments_compact=_flag_bool(
            flag_map, "attachments_compact", _bool(render.get("attachments_compact"), False)
        ),
        render_commands_compact=_flag_bool(
            flag_map, "commands_compact", _bool(render.get("commands_compact"), False)
        ),
        render_extras_compact=_flag_bool(
            flag_map, "extras_compact", _bool(render.get("extras_compact"), False)
        ),
        render_tool_output_compact=_flag_bool(
            flag_map, "tool_output_compact", _bool(render.get("tool_output_compact"), False)
        ),
        # Ticket 28.11. Plain config, no `_flag_bool`/CLI flag: unlike the
        # per-VARIANT matrix keys above (a `ccw build`/`ccw render` invocation
        # concern), this decides what `write_subagent` writes into the ARCHIVE
        # at capture/sweep time, the same layer `archive_subagents` and
        # `archive_tool_results` already govern.
        render_subagent_projections=_bool(render.get("subagent_projections"), False),
        render_html_width=_chrome(render, flag_map, "html_width", problems),
        render_html_font=_chrome(render, flag_map, "html_font", problems),
        render_html_turns=_chrome(render, flag_map, "html_turns", problems),
        render_details=_chrome(render, flag_map, "details", problems),
        render_html_dates=_chrome(render, flag_map, "html_dates", problems),
        # Ticket 20: same word-key resolver as the chrome family, different
        # family. The resolver is shared; the tables are not.
        render_thinking_withheld=_chrome(render, flag_map, THINKING_KEY, problems),
        render_tool_output_max_chars=_cap(render, flag_map, problems),
        redact_patterns=redact_patterns,
        relocate_roots=relocate_roots,
        search_roots=search_roots,
        send=target,
        send_problem=send_problem,
        send_only=send_only,
        send_only_problem=send_only_problem,
        ask=asked,
        ask_problem=ask_problem,
        ask_machine=ask_machine,
        ask_view=ask_view,
        files_unread=files_unread,
        config_errors=tuple(problems),
        inbox=Path(inbox_raw) if inbox_raw is not None else None,
    )


_SSH_KEYS = frozenset({"to", "key", "port", "key_provider"})
_SEND_KEYS = _SSH_KEYS | {"not_between"}
_ASK_KEYS = _SSH_KEYS | {"machine", "view"}
_SEND_TO = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*(@[A-Za-z0-9][A-Za-z0-9._-]*)?")


def _ssh_target(
    merged: Mapping[str, object], name: str, keys: frozenset[str]
) -> tuple[SendTarget | None, str | None]:
    """`[send]` or `[ask]`: no table is off. A table that cannot be used does nothing and
    says why, so a typo is never read as "off". rsync takes its ssh command as one line cut
    at the spaces, so no value may hold one."""
    raw = merged.get(name)
    if raw is None:
        return None, None
    if not isinstance(raw, dict):
        return None, f"[{name}] is not a table"
    table = cast(dict[str, object], raw)
    unknown = sorted(set(table) - keys)
    if unknown:
        return None, f"[{name}] has a key ccw does not know: {', '.join(unknown)}"
    to, port, provider = table.get("to"), table.get("port"), table.get("key_provider")
    if not isinstance(to, str) or not _SEND_TO.fullmatch(to):
        return None, f"[{name}].to must name a server, as LOGIN@HOST"
    key_raw = table.get("key")
    key = Path(key_raw).expanduser() if isinstance(key_raw, str) and key_raw else None
    if key is None or not key.is_absolute() or len(str(key).split()) != 1:
        return None, f"[{name}].key must be the whole path of a key file, with no space in it"
    if port is not None and (
        isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535
    ):
        return None, f"[{name}].port must be a port number"
    if provider is not None and (not isinstance(provider, str) or len(provider.split()) != 1):
        return None, f"[{name}].key_provider must be a path with no space in it"
    window = None
    if (between := table.get("not_between")) is not None:
        try:
            first, last = str(between).split("-")
            window = (time.fromisoformat(first), time.fromisoformat(last))
        except ValueError:
            window = None
        if window is None or window[0] == window[1] or window[0].tzinfo or window[1].tzinfo:
            return None, f'[{name}].not_between must be two times, as "05:00-09:00"'
    return SendTarget(to, key, port, provider, window), None


def _ask_places(
    merged: Mapping[str, object], roots: tuple[SearchRoot, ...]
) -> tuple[str | None, Path | None, str | None]:
    """`[ask].machine`, `[ask].view`, and what is wrong with them. With several search
    roots the server's own must be named: a guess would lose a machine's sessions from
    every search, or show them twice."""
    table = _table(merged, "ask")
    machine, view_raw = table.get("machine"), table.get("view")
    names = [root.machine for root in roots]
    if machine is not None and machine not in names:
        return None, None, "[ask].machine must be the name of one of the [search.roots]"
    if machine is None and names:
        return None, None, (
            "[ask].machine must say which of the [search.roots] the server answers for"
        )
    view = Path(view_raw).expanduser() if isinstance(view_raw, str) and view_raw else None
    if view_raw is not None and (view is None or not view.is_absolute()):
        return None, None, "[ask].view must be the whole path of a folder"
    return cast("str | None", machine), view, None


def _search_roots(merged: Mapping[str, object], problems: list[str]) -> tuple[SearchRoot, ...]:
    """`[search.roots.<machine>]` tables: `path` required, `mount` optional.

    A table without a usable `path` is recorded and left out rather than guessed
    at (R5): search is read-only, so a typo costs that root's hits, which the
    problem line names, and never a write."""
    roots_raw = _table(_table(merged, "search"), "roots")
    found: list[SearchRoot] = []
    for machine, raw in roots_raw.items():
        if not isinstance(raw, dict):
            problems.append(f"[search.roots.{machine}] is not a table")
            continue
        table = cast(dict[str, object], raw)
        path_raw = _str_or_none(table.get("path"))
        if path_raw is None:
            problems.append(f"[search.roots.{machine}] has no path")
            continue
        found.append(
            SearchRoot(
                machine=machine,
                path=Path(path_raw).expanduser(),
                mount=_str_or_none(table.get("mount")),
            )
        )
    return tuple(found)


def _resolve_root(
    home: str,
    file_data: Mapping[str, object],
    env: Mapping[str, str],
    flags: Mapping[str, str],
) -> Path:
    """Root precedence: default ($HOME/cc-warehouse-data) < file `root` < CCW_ROOT
    env < flags `root`. The data-root config file cannot set root (it lives inside
    root), so only the XDG-tier `root` participates here."""
    root = Path(home) / _DEFAULT_ROOT_NAME
    file_root = _str_or_none(file_data.get("root"))
    if file_root is not None:
        root = Path(file_root)
    if "CCW_ROOT" in env:
        env_root = env["CCW_ROOT"]
        if env_root:
            root = Path(env_root)
    flag_root = _str_or_none(flags.get("root"))
    if flag_root is not None:
        root = Path(flag_root)
    return root
