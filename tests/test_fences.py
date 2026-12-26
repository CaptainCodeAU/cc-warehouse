"""Static fence tests: structural rules enforced as gates from commit one.

These scan the runtime source tree (src/cc_warehouse) and are expected to be
GREEN at all times, including before implementation; they make whole failure
classes impossible rather than testing behavior (FINDINGS F1, F6, F9; DESIGN
R2, R4, R7, R8).
"""

import ast
import sys
from pathlib import Path

from conftest import SRC_ROOT, TESTS_ROOT

# Modules sanctioned to delete files, and only inside projections/ / shares/
# (DESIGN R4: the projections/shares rebuild module).
DELETE_SANCTIONED = {"build.py", "share.py"}

# The O_EXCL lock helpers in store.py may remove lock files: DESIGN section 13's
# closed list sanctions lock files "created/removed with O_EXCL semantics" and
# DESIGN R4's closed list names lock release. Function-scoped so the store's
# object/catalog surface stays delete-free. Decided at slice-01 triage,
# 2026-07-18 (principal). Since W-20260929-A84 the lock is a kernel flock and
# only release_lock removes its file; the pre-A84 O_EXCL code survives, under
# the _pid_ names, as the labelled PID FALLBACK for a platform without fcntl,
# removing the same lock files it always did. Same files, same closed list.
LOCK_DELETE_SANCTIONED: dict[str, set[str]] = {
    "store.py": {"acquire_lock", "release_lock", "_pid_acquire_lock", "_pid_release_lock"},
}

# The ONE function allowed to compare a file's size for equality (W-20260929-A74;
# ruling: Gavin, 2026-09-29, option 1; fence exemption approved as option A, same
# day, recorded in DESIGN 15). It is `ccw doctor`'s quick integrity
# screen, and it never decides identity: a size DIFFERENCE is reported as a
# mismatch (sound, different lengths are different bytes), an equal size only
# means "not checked further here", and the full sha256 check in `ccw repair`
# and `ccw archive --verify` still owns "are these the same bytes". Nothing
# captures, dedups, skips or overwrites on its answer. Named by function, not by
# line, so the exemption cannot quietly widen; a rename fails the fence below.
SIZE_EQUALITY_SANCTIONED: dict[str, set[str]] = {
    "archive.py": {"_size_matches"},
    # ccw search (#8549): "has this JSONL changed since the disposable index
    # last read it", never "are these the same bytes" (DESIGN 15, 2026-12-10,
    # item 4). Hashing instead would read the whole archive over SMB per update.
    "search.py": {"_read_folder"},
    # The daily send (#11540): "is this still the file that was sent", asked only on
    # the machine, to leave out reading 37 GB each time (DESIGN 15, 2026-12-26). A
    # full send reads and hashes every file, and the server never asks it.
    "send.py": {"_unchanged"},
}

# Modules sanctioned to open file handles for writing: store.py owns the write
# primitive (tmp + os.replace) and the O_EXCL locks; notify.py owns the
# O_APPEND audit log (DESIGN section 13 closed list).
WRITE_SANCTIONED = {"store.py", "notify.py"}

# R8 / F6: guarantee words in runtime strings must cite the oracle test that
# proves them. (file name, word) -> test function name that must exist.
GUARANTEE_WORDS = ("atomic", "identical", "byte-equal", "byte for byte", "never delete")
GUARANTEE_PROOFS: dict[tuple[str, str], str] = {
    ("store.py", "atomic"): "test_interrupted_write_leaves_no_partial_final_file",
    ("relocate.py", "atomic"): "test_interrupted_write_leaves_no_partial_final_file",
    # The memory pass (2026-11-02) never deletes from the archive, on the
    # principal's ruling; the whole-folder deletion test is what proves it.
    ("sweep.py", "never delete"): (
        "test_a_whole_memory_folder_deleted_at_the_source_stays_in_the_archive"
    ),
    # render.py's compact-variant note claims the DEFAULT wording is unchanged
    # from v1. The slice-14 regression anchor is what proves it: it renders with
    # default options and compares all four files against bytes captured from the
    # pre-slice tree (DESIGN 15 entry 2026-08-01, shared rule b).
    ("render.py", "identical"): "test_default_options_render_the_pre_slice_bytes",
    # archive.py (ticket 19). Both words are load-bearing claims about the tree
    # that IS the product, so both cite a test that proves that exact word. The
    # mapping grows when a guarantee is added; it is never the place to excuse
    # one, which is why each entry names a test rather than a reason.
    ("archive.py", "atomic"): "test_interrupted_write_leaves_no_partial_final_file",
    # build.py's sub-agent naming claims a name is "identical on any machine".
    # The proof is the parametrized zone test: same payload, four machine TZs,
    # one name (ticket 21b).
    ("build.py", "identical"): "test_the_zone_comes_from_config_not_the_machine",
    ("archive.py", "never delete"): "test_the_archive_module_has_no_deletion_primitive_at_all",
    # W-20260929-A82 send-back. archive.py's restore puts a file back "byte for
    # byte" and doctor.py's missing-manifest rule needs copies equal to their
    # sources "byte for byte": each test compares the actual bytes. cli.py's
    # stray-temp report "never deletes" one: its test asserts the file is still there.
    ("archive.py", "byte for byte"): "test_repair_restores_a_changed_file_from_its_intact_source",
    ("doctor.py", "byte for byte"): "test_a_missing_manifest_is_not_rerendered_over_damage",
    ("cli.py", "never delete"): "test_a_stray_temp_file_is_reported_by_repair_not_recorded",
    # `sidecar_bytes` claims an unchanged project produces BYTE-IDENTICAL output.
    # That is not a nicety: it is what `write_project_file`'s skip rests on, and
    # the skip is what stops a 4,756-payload import rewriting one sidecar
    # thousands of times (ticket 28.21). The proof is behavioural rather than a
    # string comparison: capture twice into one project and assert the sidecar's
    # mtime did not move, which can only hold if the second render was identical.
    ("archive.py", "identical"): "test_an_unchanged_sidecar_is_not_rewritten",
    # sweep.py's pre-filter docstring (ticket 31.3) claims two identical files
    # both new to one run still go stored + duplicate-invocation, unaffected
    # by the once-up-front catalog snapshot. Proved directly: two files with
    # the same content, neither cataloged before this run starts.
    ("sweep.py", "identical"): (
        "test_two_identical_new_files_in_one_sweep_still_get_stored_then_duplicate"
    ),
}


def runtime_files() -> list[Path]:
    files = sorted(SRC_ROOT.glob("*.py"))
    assert files, f"no runtime files under {SRC_ROOT}"
    return files


def parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def test_runtime_is_stdlib_only() -> None:
    """DESIGN R7: a third-party import anywhere in runtime code is a rejection."""
    offenders: list[str] = []
    for path in runtime_files():
        for node in ast.walk(parse(path)):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            for name in names:
                top = name.split(".")[0]
                if top != "cc_warehouse" and top not in sys.stdlib_module_names:
                    offenders.append(f"{path.name}: import {name}")
    assert not offenders, f"non-stdlib imports in runtime code (R7): {offenders}"


def _is_delete_call(node: ast.Call) -> str | None:
    func = node.func
    if not isinstance(func, ast.Attribute):
        return None
    attr = func.attr
    if isinstance(func.value, ast.Name) and func.value.id in {"os", "shutil"}:
        if (func.value.id, attr) in {
            ("os", "remove"),
            ("os", "unlink"),
            ("os", "rmdir"),
            ("os", "removedirs"),
            ("shutil", "rmtree"),
        }:
            return f"{func.value.id}.{attr}"
        return None
    # Method-style deletions (Path.unlink, Path.rmdir) on any receiver.
    if attr in {"unlink", "rmdir", "rmtree"}:
        return f".{attr}"
    return None


def test_no_deletion_primitives_outside_rebuild_modules() -> None:
    """DESIGN R4 / FINDINGS F9: the store's object/catalog surface has no delete
    primitive; file removal exists only in the projections/shares rebuild modules
    and the O_EXCL lock helpers (DESIGN section 13 closed list)."""
    offenders: list[str] = []
    for path in runtime_files():
        if path.name in DELETE_SANCTIONED:
            continue
        tree = parse(path)
        sanctioned_funcs = LOCK_DELETE_SANCTIONED.get(path.name, set())
        skip_lines: set[int] = set()
        for top in tree.body:
            if isinstance(top, ast.FunctionDef) and top.name in sanctioned_funcs:
                skip_lines.update(range(top.lineno, (top.end_lineno or top.lineno) + 1))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and node.lineno not in skip_lines:
                hit = _is_delete_call(node)
                if hit:
                    offenders.append(f"{path.name}:{node.lineno} {hit}")
    assert not offenders, f"deletion primitives outside sanctioned modules (R4): {offenders}"


def _compare_uses_stat_field(node: ast.Compare) -> str | None:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Attribute) and sub.attr in {
            "st_size",
            "st_mtime",
            "st_mtime_ns",
        }:
            return sub.attr
    return None


def test_no_size_or_mtime_EQUALITY_anywhere() -> None:
    """FINDINGS F1: a size or mtime must never decide whether two things are the
    same. Identity is sha256, with no cheap-attribute shortcut anywhere.

    NARROWED 2026-08-03 to EQUALITY, which is what F1 is actually about, after
    it fired on a comparison R1's own amendment permits.

    R1 as amended 2026-08-02 names three different questions. "Are these the same
    bytes" is sha256's alone and using size for it is still the bug F1 exists to
    prevent. "Which of two payloads KNOWN to differ is larger" is a separate
    question that size is the correct answer to, and the archive's replace-if-
    larger rule asks exactly that. The old fence banned both.

    It also could not have held the line it claimed: it inspected the Compare
    node only, so `if len(data) > path.stat().st_size:` tripped while
    `size = path.stat().st_size; if len(data) > size:` did not. archive.py
    already contained the second form. A fence defeated by a local variable
    teaches the next reader to add the local, which is worse than no fence.

    So it now bans the ORDERING-FREE operators - `==`, `!=`, `is`, `is not` -
    which are the ones that can express identity, and permits `<` / `>`, which
    cannot. That is narrower in letter and truer to F1 in effect.
    """
    identity_ops = (ast.Eq, ast.NotEq, ast.Is, ast.IsNot)
    offenders: list[str] = []
    found_sanctioned: set[tuple[str, str]] = set()
    for path in runtime_files():
        tree = parse(path)
        sanctioned_funcs = SIZE_EQUALITY_SANCTIONED.get(path.name, set())
        skip_lines: set[int] = set()
        for top in tree.body:
            if isinstance(top, ast.FunctionDef) and top.name in sanctioned_funcs:
                found_sanctioned.add((path.name, top.name))
                skip_lines.update(range(top.lineno, (top.end_lineno or top.lineno) + 1))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Compare) or node.lineno in skip_lines:
                continue
            if not any(isinstance(op, identity_ops) for op in node.ops):
                continue
            hit = _compare_uses_stat_field(node)
            if hit:
                offenders.append(f"{path.name}:{node.lineno} tests {hit} for equality")
    assert not offenders, f"stat-attribute EQUALITY, identity by proxy (F1): {offenders}"
    wanted = {(name, func) for name, funcs in SIZE_EQUALITY_SANCTIONED.items() for func in funcs}
    assert found_sanctioned == wanted, (
        f"a sanctioned size-equality function no longer exists: {wanted - found_sanctioned}"
    )


def test_a_size_comparison_is_ordering_only_and_says_why() -> None:
    """The other half of the narrowing: an ordering comparison on a stat field is
    permitted, but it has to be ATTRIBUTABLE. Every one carries a comment naming
    the amended R1, so a future reader meets the reasoning at the call site
    rather than having to find this test."""
    unexplained: list[str] = []
    for path in runtime_files():
        text = path.read_text(encoding="utf-8")
        lines = text.splitlines()
        for node in ast.walk(parse(path)):
            if not isinstance(node, ast.Compare) or not _compare_uses_stat_field(node):
                continue
            window = "\n".join(lines[max(0, node.lineno - 12) : node.lineno])
            if "R1" not in window:
                unexplained.append(f"{path.name}:{node.lineno}")
    assert not unexplained, (
        f"size/mtime ordering comparisons with no R1 rationale nearby: {unexplained}"
    )


def _is_write_open(node: ast.Call) -> str | None:
    func = node.func
    # builtins.open(path, "w"/"a"/"x"/...b) with a write-capable mode.
    if isinstance(func, ast.Name) and func.id == "open":
        mode: object = "r"
        if len(node.args) >= 2:
            arg = node.args[1]
            mode = arg.value if isinstance(arg, ast.Constant) else None
        for kw in node.keywords:
            if kw.arg == "mode":
                mode = kw.value.value if isinstance(kw.value, ast.Constant) else None
        if mode is None:
            return "open(with non-literal mode)"
        if isinstance(mode, str) and any(c in mode for c in "wax+"):
            return f"open(mode={mode!r})"
        return None
    if isinstance(func, ast.Attribute):
        if func.attr in {"write_text", "write_bytes"}:
            return f".{func.attr}"
        if (
            func.attr == "open"
            and isinstance(func.value, ast.Name)
            and func.value.id == "os"
        ):
            return "os.open"
    return None


def test_write_handles_only_in_sanctioned_modules() -> None:
    """DESIGN R2: atomic_write (tmp + os.replace) is the only file write path;
    direct write_text / open('w') on final paths is a rejection. Closed
    exceptions: SQLite's own writes, the O_APPEND audit log, O_EXCL locks."""
    offenders: list[str] = []
    for path in runtime_files():
        if path.name in WRITE_SANCTIONED:
            continue
        for node in ast.walk(parse(path)):
            if isinstance(node, ast.Call):
                hit = _is_write_open(node)
                if hit:
                    offenders.append(f"{path.name}:{node.lineno} {hit}")
    assert not offenders, f"write handles outside sanctioned modules (R2): {offenders}"


def _string_constants(tree: ast.Module) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            out.append((node.lineno, node.value))
    return out


def _proof_exists(test_name: str) -> bool:
    for path in TESTS_ROOT.glob("test_*.py"):
        if f"def {test_name}(" in path.read_text(encoding="utf-8"):
            return True
    return False


def test_guarantee_words_cite_their_proving_test() -> None:
    """DESIGN R8 / FINDINGS F6: any guarantee word in a runtime string or
    docstring must map to an existing oracle test that proves that word."""
    problems: list[str] = []
    for path in runtime_files():
        for lineno, text in _string_constants(parse(path)):
            lowered = text.lower()
            for word in GUARANTEE_WORDS:
                if word in lowered:
                    proof = GUARANTEE_PROOFS.get((path.name, word))
                    if proof is None:
                        problems.append(
                            f"{path.name}:{lineno} says {word!r} with no proof mapping"
                        )
                    elif not _proof_exists(proof):
                        problems.append(
                            f"{path.name}:{lineno} cites missing test {proof!r}"
                        )
    assert not problems, f"unproven guarantee words (R8/F6): {problems}"


def test_prompt_wrappers_carry_no_logic() -> None:
    """DESIGN R9 / FINDINGS F8: wrapper entry points carry env only. The console
    scripts must resolve to the single cli:main implementation."""
    text = (SRC_ROOT.parent.parent / "pyproject.toml").read_text(encoding="utf-8")
    assert 'ccw = "cc_warehouse.cli:main"' in text
    assert 'cc-warehouse = "cc_warehouse.cli:main"' in text
