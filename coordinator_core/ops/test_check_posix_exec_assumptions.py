"""Tests for coordinator_core.ops.check_posix_exec_assumptions.

Covers all five BLOCKING violation classes with RED-case fixtures (a temp
git repo seeded with a deliberately violating file, per DR: "a guard that
has never been observed to fail is not verified" -- 2026-06-17's
check-windows-python-shebang.sh shipped globbing *.py only and never once
caught the extensionless CLIs it existed to protect; this suite exercises
every detector against real violating fixtures, not just the clean
real-tree case) plus the two REPORT-ONLY classes, plus the ratchet
(ok/new-violation) and append-forbidden (baseline growth) contracts, plus a
real-tree wiring check against this repo's own committed baseline.

Classes 4-5 (path_separator, posix_mode_bits) and the report-only classes
(unresolved_cross_path, unclassified) are AST-scanned Python-code patterns,
so each gets BOTH a red-case fixture (detector fires) AND a false-positive
fixture proving the correct/idiomatic form does NOT fire (os.sep,
os.path.join, pathlib.Path, a Windows-guarded os.access call is still
flagged as debt -- see module docstring -- but the *fixed* form using
os.path.join must not be).
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from coordinator_core.ops import check_posix_exec_assumptions  # noqa: E402
from coordinator_core.testing import git_setup
from coordinator_core.ops.check_posix_exec_assumptions import (  # noqa: E402
    ALL_CLASSES,
    CLASSES,
    EXEMPT_PREFIXES,
    EXEMPTIONS,
    IMPLICIT_ENCODING_CLASSES,
    PREFIX_EXCLUDABLE_CLASSES,
    REPO_CONTENT_ROOT,
    REPO_PROJECT_MAKIMA,
    REPORT_ONLY_CLASSES,
    TIER_A_CLASSES,
    assert_baseline_not_grown,
    check_against_baseline,
    check_implicit_encoding_zero_tolerance,
    check_no_stale_baseline_entries,
    check_no_stale_exempt_prefixes,
    check_no_stale_exemptions,
    check_no_stale_fixture_markers,
    check_tier_a_zero_tolerance,
    is_prefix_excluded,
    _normalize_repo_key,
    main,
    repo_key_for_root,
    scan,
)
from coordinator_core.testing import symlink_capability

# Declared, not excused: this file spawns a real git process because the
# detectors under test read real git-index state -- mode bits (100755 vs
# 100644), symlink blobs, and case-collision entries -- that cannot be
# produced by a mock filesystem, only by a real `git add`/index write. Each
# test seeds its own repo with a specific violating (or non-violating)
# fixture via `_init_repo`, so the fixture is not hoisted to module scope --
# per-test isolation across dozens of distinct violation-class scenarios.
# The spawn ratchet's `_BASELINE` is shrink-only pre-existing residue and is
# explicitly not the route for this file --
# coordinator_core/tests/test_no_new_spawning_tests.py Rule 2.
pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
# Split so the scanner's line match does not read this file's own specimen text as a live marker.
_FIXTURE_COMMENT = "# posix-exec-" + "fixture"


def _git(root, *args) -> None:
    git_setup.run(
        ["git", "-C", str(root)] + list(args),
        capture_output=True,
        text=True,
        check=True,
        creationflags=_NO_WINDOW,
    )


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "fixture-repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    return repo


def _commit_all(repo: Path, message: str = "seed", exec_paths=()) -> None:
    """Commit the tree; `exec_paths` get index mode 100755 through
    `update-index --chmod=+x`, since NTFS has no exec bit for `chmod` to set."""
    _git(repo, "add", "-A")
    for relpath in exec_paths:
        _git(repo, "update-index", "--chmod=+x", relpath)
    _git(repo, "commit", "-q", "-m", message)


def _stage_by_name(repo: Path, relpath: str, text: str = "fixture\n") -> None:
    """Index a path through the object database, never the working tree: a
    reserved device name, a forbidden character or an over-long path cannot be
    written on Windows, and `git add -A` exits 128 on it."""
    blob = subprocess.run(
        ["git", "-C", str(repo), "hash-object", "-w", "--stdin"],
        input=text,
        capture_output=True,
        text=True,
        check=True,
        creationflags=_NO_WINDOW,
    ).stdout.strip()
    _git(
        repo, "-c", "core.protectNTFS=false",
        "update-index", "--add", "--cacheinfo", f"100644,{blob},{relpath}",
    )


# ---------------------------------------------------------------------------
# Class 1: env-stripped shebang.
# ---------------------------------------------------------------------------

def test_scan_detects_env_shebang_violation(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    victim = repo / "tool.sh"
    victim.write_text("#!/usr/bin/env bash\necho hi\n")
    _commit_all(repo)

    result = scan(repo)

    assert "tool.sh" in result["env_shebang"]


def test_scan_does_not_flag_direct_shebang(tmp_path: Path) -> None:
    """A direct (non-env) shebang like `#!/bin/bash` is NOT this class --
    negative control proving the detector isn't over-broad."""
    repo = _init_repo(tmp_path)
    (repo / "tool.sh").write_text("#!/bin/bash\necho hi\n")
    _commit_all(repo)

    result = scan(repo)

    assert "tool.sh" not in result["env_shebang"]


# ---------------------------------------------------------------------------
# Class 2: extensionless #!-executable.
# ---------------------------------------------------------------------------

def test_scan_detects_extensionless_exec_violation(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "my-cli").write_text("#!/bin/sh\necho hi\n")
    _commit_all(repo)

    result = scan(repo)

    assert "my-cli" in result["extensionless_exec"]


def test_scan_does_not_flag_extensioned_shebang_file(tmp_path: Path) -> None:
    """A `.py`/`.sh`-suffixed shebang file is NOT this class -- negative
    control: this is exactly the gap check-windows-python-shebang.sh's
    *.py-only glob left open (it never scanned extensionless CLIs), inverted
    here to prove THIS detector's boundary is drawn on purpose."""
    repo = _init_repo(tmp_path)
    (repo / "my-cli.sh").write_text("#!/bin/sh\necho hi\n")
    _commit_all(repo)

    result = scan(repo)

    assert "my-cli.sh" not in result["extensionless_exec"]


def test_scan_does_not_flag_extensionless_non_shebang_file(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "README").write_text("just a readme, no shebang\n")
    _commit_all(repo)

    result = scan(repo)

    assert "README" not in result["extensionless_exec"]


# ---------------------------------------------------------------------------
# Class 3: git mode 100755.
# ---------------------------------------------------------------------------

def test_scan_detects_mode_100755_violation(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    victim = repo / "data.txt"
    victim.write_text("not even a script\n")
    _commit_all(repo, exec_paths=["data.txt"])

    result = scan(repo)

    assert "data.txt" in result["mode_100755"]


def test_scan_does_not_flag_mode_100644(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "data.txt").write_text("not a script\n")
    _commit_all(repo)

    result = scan(repo)

    assert "data.txt" not in result["mode_100755"]


def test_scan_all_three_classes_are_independent_tells(tmp_path: Path) -> None:
    """A single file can trip more than one class at once (e.g. an
    extensionless env-shebang executable at mode 100755) -- classes are not
    mutually exclusive categories, matching the module docstring."""
    repo = _init_repo(tmp_path)
    victim = repo / "combo-cli"
    victim.write_text("#!/usr/bin/env python3\nprint('hi')\n")
    _commit_all(repo, exec_paths=["combo-cli"])

    result = scan(repo)

    assert "combo-cli" in result["env_shebang"]
    assert "combo-cli" in result["extensionless_exec"]
    assert "combo-cli" in result["mode_100755"]


# ---------------------------------------------------------------------------
# Tier A: checkout-breaker classes (exact, zero-tolerance, no baseline).
# ---------------------------------------------------------------------------

@symlink_capability.requires_symlink_capability
def test_scan_detects_symlink_in_index(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "target.txt").write_text("real file\n")
    (repo / "link.txt").symlink_to("target.txt")
    _commit_all(repo)

    result = scan(repo)

    assert "link.txt" in result["symlink_in_index"]


def test_scan_does_not_flag_regular_file_as_symlink(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "plain.txt").write_text("not a symlink\n")
    _commit_all(repo)

    result = scan(repo)

    assert "plain.txt" not in result["symlink_in_index"]


def test_scan_detects_case_collision(tmp_path: Path) -> None:
    """Two blobs added directly to the git index under case-differing
    names -- writing both through the filesystem doesn't work as a fixture
    on a case-insensitive host filesystem (macOS/Windows), where the second
    write silently collapses onto the first; the git index itself has no
    such restriction, which is exactly why this class exists."""
    repo = _init_repo(tmp_path)
    blob = subprocess.run(
        ["git", "-C", str(repo), "hash-object", "-w", "--stdin"],
        input="collision fixture\n",
        capture_output=True,
        text=True,
        check=True,
        creationflags=_NO_WINDOW,
    ).stdout.strip()
    _git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},Readme.md")
    _git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},readme.md")
    _git(repo, "commit", "-q", "-m", "seed case collision")

    result = scan(repo)

    assert "Readme.md" in result["case_collision"]
    assert "readme.md" in result["case_collision"]


def test_scan_does_not_flag_distinct_names_as_case_collision(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "readme.md").write_text("one\n")
    (repo / "changelog.md").write_text("two\n")
    _commit_all(repo)

    result = scan(repo)

    assert "readme.md" not in result["case_collision"]
    assert "changelog.md" not in result["case_collision"]


def test_scan_detects_reserved_device_name(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _stage_by_name(repo, "con.txt")
    _git(repo, "commit", "-q", "-m", "seed")

    result = scan(repo)

    assert "con.txt" in result["reserved_filename"]


def test_scan_detects_reserved_device_name_in_subdirectory(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _stage_by_name(repo, "logs/aux", "reserved component, not just basename\n")
    _git(repo, "commit", "-q", "-m", "seed")

    result = scan(repo)

    assert "logs/aux" in result["reserved_filename"]


def test_scan_detects_forbidden_path_character(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _stage_by_name(repo, "report<final>.txt", "forbidden char on Windows\n")
    _git(repo, "commit", "-q", "-m", "seed")

    result = scan(repo)

    assert "report<final>.txt" in result["reserved_filename"]


def test_scan_does_not_flag_ordinary_filename_as_reserved(tmp_path: Path) -> None:
    """Negative control: a name merely CONTAINING a reserved word (e.g.
    'console.py') must not be flagged -- only the exact stem matches."""
    repo = _init_repo(tmp_path)
    (repo / "console.py").write_text("not reserved -- 'con' is a substring, not the stem\n")
    _commit_all(repo)

    result = scan(repo)

    assert "console.py" not in result["reserved_filename"]


def test_scan_detects_path_too_long(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    long_name = "x" * 220
    _stage_by_name(repo, long_name, "too long once a clone root is prepended\n")
    _git(repo, "commit", "-q", "-m", "seed")

    result = scan(repo)

    assert long_name in result["path_too_long"]


def test_scan_does_not_flag_short_path(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "short.txt").write_text("fine\n")
    _commit_all(repo)

    result = scan(repo)

    assert "short.txt" not in result["path_too_long"]


def test_check_tier_a_zero_tolerance_passes_on_clean_repo(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "fine.txt").write_text("nothing wrong here\n")
    _commit_all(repo)

    ok, msg = check_tier_a_zero_tolerance(repo)

    assert ok is True
    assert "OK" in msg


def test_check_tier_a_zero_tolerance_fails_on_any_violation_no_baseline_needed(tmp_path: Path) -> None:
    """Tier A has NO baseline concept -- a single violation fails
    immediately, unlike CLASSES/REPORT_ONLY_CLASSES which compare against a
    frozen baseline file."""
    repo = _init_repo(tmp_path)
    # `con` is the DOS console device on Windows: a working-tree file of that
    # name cannot be read back, so the entry goes in through the object database.
    blob = subprocess.run(
        ["git", "-C", str(repo), "hash-object", "-w", "--stdin"],
        input="reserved\n",
        capture_output=True,
        text=True,
        check=True,
        creationflags=_NO_WINDOW,
    ).stdout.strip()
    _git(
        repo, "-c", "core.protectNTFS=false",
        "update-index", "--add", "--cacheinfo", f"100644,{blob},con.txt",
    )
    _git(repo, "commit", "-q", "-m", "seed")

    ok, msg = check_tier_a_zero_tolerance(repo)

    assert ok is False
    assert "con.txt" in msg
    assert "reserved_filename" in msg


# ---------------------------------------------------------------------------
# implicit_encoding: zero-tolerance, separate failure axis from Tier A
# (data corruption, not checkout-breaking), deliberately scoped to bare
# open() only -- NOT .open()/.read_text()/.write_text() attribute calls,
# which need receiver-type tracking to avoid firing on any object exposing
# those method names (a ~400-hit false-positive probe on this fleet).
# ---------------------------------------------------------------------------

def test_scan_detects_implicit_encoding(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "def read(p):\n    with open(p, 'r') as f:\n        return f.read()\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" in result["implicit_encoding"]


def test_scan_detects_implicit_encoding_default_mode(tmp_path: Path) -> None:
    """No mode argument at all -- default 'r' is text, still a violation."""
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "def read(p):\n    with open(p) as f:\n        return f.read()\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" in result["implicit_encoding"]


def test_scan_does_not_flag_open_with_encoding(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "def read(p):\n    with open(p, 'r', encoding='utf-8') as f:\n        return f.read()\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" not in result["implicit_encoding"]


def test_scan_does_not_flag_binary_mode_open(tmp_path: Path) -> None:
    """Negative control: 'rb'/'wb' are byte streams -- encoding is
    meaningless there, not a violation."""
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "def read(p):\n    with open(p, 'rb') as f:\n        return f.read()\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" not in result["implicit_encoding"]


def test_scan_does_not_flag_pathlib_open_attribute_call(tmp_path: Path) -> None:
    """Deliberate scope boundary: `Path(...).open()` (an attribute call,
    not a bare `open()` Name call) is NOT matched -- this class is
    scoped to the builtin `open()` form only, precisely because matching
    on the attribute name alone (with no receiver-type confirmation)
    produced a ~400-hit false-positive bucket in a probe of this fleet."""
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "from pathlib import Path\n\n"
        "def read(p):\n    with Path(p).open('r') as f:\n        return f.read()\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" not in result["implicit_encoding"]


def test_scan_does_not_flag_open_with_variable_mode_argument(tmp_path: Path) -> None:
    """Negative-spec pinning the 2026-08-03 narrowing: a mode passed through
    a variable cannot be classified as binary or text at all, so it must
    never produce a finding -- the pre-fix behaviour treated an unresolved
    mode as "not binary" and false-fired on a caller genuinely passing a
    binary mode through. A future widen that goes back to guessing must fail
    this test loudly."""
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "def read(p, mode):\n    with open(p, mode) as f:\n        return f.read()\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" not in result["implicit_encoding"]


def test_scan_does_not_flag_open_with_variable_mode_keyword(tmp_path: Path) -> None:
    """Same narrowing, keyword-argument spelling (`open(p, mode=m)`)."""
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "def read(p, m):\n    with open(p, mode=m) as f:\n        return f.read()\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" not in result["implicit_encoding"]


def test_check_implicit_encoding_zero_tolerance_passes_on_clean_repo(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "def read(p):\n    with open(p, 'r', encoding='utf-8') as f:\n        return f.read()\n"
    )
    _commit_all(repo)

    ok, msg = check_implicit_encoding_zero_tolerance(repo)

    assert ok is True
    assert "OK" in msg


def test_check_implicit_encoding_zero_tolerance_fails_on_any_violation(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "def read(p):\n    with open(p) as f:\n        return f.read()\n"
    )
    _commit_all(repo)

    ok, msg = check_implicit_encoding_zero_tolerance(repo)

    assert ok is False
    assert "tool.py" in msg
    assert "implicit_encoding" in msg


# ---------------------------------------------------------------------------
# Class 4: hardcoded path separator.
# ---------------------------------------------------------------------------

def test_scan_does_not_flag_path_separator_replace_normalization_hack(tmp_path: Path) -> None:
    """2026-08-14 (C1): the `.replace('/', '\\\\')` arm was DROPPED
    OUTRIGHT as measured-noise-dominant (07-31 lesson: 27/28 ratchet hits
    false positives) rather than restated as a dataflow-dependent property
    the flat `ast.walk` cannot decide -- was
    `test_scan_detects_path_separator_replace_normalization_hack`, a
    positive control, before this change; now a negative control proving
    the arm is genuinely gone, not merely narrowed."""
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "def norm(p):\n    return p.replace('/', '\\\\')\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" not in result["path_separator"]


def test_scan_does_not_flag_path_separator_literal_backslash_concat(tmp_path: Path) -> None:
    """2026-08-14 (C1): the literal `'\\\\'` string-concatenation arm was
    dropped outright -- see
    test_scan_does_not_flag_path_separator_replace_normalization_hack's
    docstring for why. Was
    test_scan_detects_path_separator_literal_backslash_concat, a positive
    control, before this change."""
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "def build(a, b):\n    return a + '\\\\' + b\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" not in result["path_separator"]


def test_scan_does_not_flag_path_separator_manual_split(tmp_path: Path) -> None:
    """2026-08-14 (C1): the `.split('\\\\')` arm was dropped outright --
    see test_scan_does_not_flag_path_separator_replace_normalization_hack's
    docstring for why. Was test_scan_detects_path_separator_manual_split, a
    positive control, before this change."""
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "def parts(p):\n    return p.split('\\\\')\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" not in result["path_separator"]


def test_scan_does_not_flag_os_path_join(tmp_path: Path) -> None:
    """Negative control: os.path.join is THE FIX, not the violation -- must
    be structurally invisible to the path_separator detector."""
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "import os\n\ndef build(a, b):\n    return os.path.join(a, b)\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" not in result["path_separator"]


def test_scan_does_not_flag_pathlib_usage(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "from pathlib import Path\n\ndef build(a, b):\n    return Path(a) / b\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" not in result["path_separator"]


def test_scan_does_not_flag_os_sep(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "import os\n\ndef build(a, b):\n    return a + os.sep + b\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" not in result["path_separator"]


# ---------------------------------------------------------------------------
# Report-only class: posix_path_assumption (AC1, C1, 2026-08-14).
#
# Prior to this class's introduction, `os.sep` compared or split against a
# stored/foreign path had NO detector at all -- neither `path_separator`
# (which only ever matched literal-backslash shapes) nor any other class
# saw it. `test_scan_detects_posix_path_assumption_comparison` /
# `_split` below are that gap's red evidence: before `_is_os_sep` and its
# two call sites in `_scan_python_file` existed, both fixtures produced an
# EMPTY `result["posix_path_assumption"]` (the key itself didn't exist in
# `ALL_CLASSES` at all) -- these tests only pass now that the detector does.
# ---------------------------------------------------------------------------

def test_scan_detects_posix_path_assumption_comparison(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "import os\n\ndef is_root_component(part):\n    return part == os.sep\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" in result["posix_path_assumption"]


def test_scan_detects_posix_path_assumption_in_comparison(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "import os\n\ndef looks_like_a_path(s):\n    return os.sep in s\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" in result["posix_path_assumption"]


def test_scan_detects_posix_path_assumption_split(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "import os\n\ndef parts(stored_path):\n    return stored_path.split(os.sep)\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" in result["posix_path_assumption"]


def test_scan_does_not_flag_forward_slash_joined_construction(tmp_path: Path) -> None:
    """Negative control (AC1, review-struck scope): a `"/"`-joined path
    construction is valid, unmodified, on Windows and is deliberately NOT
    part of this class -- only `os.sep` compared/split against a path is."""
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        'def build(a, b):\n    return a + "/" + b\n'
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" not in result["posix_path_assumption"]


def test_scan_does_not_flag_os_path_join_embedded_separator(tmp_path: Path) -> None:
    """Negative control (AC1, review-struck scope): `os.path.join` is
    valid, unmodified, on Windows regardless of the separator embedded in
    its implementation -- it is the fix, never a `posix_path_assumption`
    violation."""
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "import os\n\ndef build(a, b):\n    return os.path.join(a, b)\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" not in result["posix_path_assumption"]


def test_scan_does_not_flag_os_sep_guarded_comparison(tmp_path: Path) -> None:
    """Same platform-guard recognition `path_separator`/`posix_mode_bits`
    get -- an `os.sep` comparison structurally unreachable on Windows is
    correct cross-platform code, not debt."""
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "import os\n\n"
        "def check(part):\n"
        "    if os.name != 'nt':\n"
        "        return part == os.sep\n"
        "    return False\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" not in result["posix_path_assumption"]


def test_posix_path_assumption_is_report_only_not_blocking(tmp_path: Path) -> None:
    """AC1: landed as a NEW, SEPARATE, REPORT-ONLY class -- not merged into
    `path_separator`'s existing gate behavior, and never blocking on its
    own until a future, separately-reviewed promotion."""
    assert "posix_path_assumption" in REPORT_ONLY_CLASSES
    assert "posix_path_assumption" not in CLASSES


def test_posix_path_assumption_never_fails_check_against_baseline(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "import os\n\ndef check(part):\n    return part == os.sep\n"
    )
    _commit_all(repo)

    baseline_path = repo / "state" / "posix-exec-baseline.json"  # absent

    ok, msg = check_against_baseline(repo, baseline_path)

    assert ok is True
    assert "tool.py" in msg
    assert "posix_path_assumption" in msg


# ---------------------------------------------------------------------------
# Fixture-recognition mechanism (AC4, C1): a suppression marker for a test
# file's own deliberately violation-shaped specimen data, built to satisfy
# three testable constraints rather than as a per-file EXEMPTIONS grant.
# ---------------------------------------------------------------------------

def test_fixture_marker_admissibility_honoured_in_test_path_file(tmp_path: Path) -> None:
    """Constraint 1: the marker suppresses the annotated finding when the
    file matches the repo's test-path predicate (here, a `test_*.py`
    basename)."""
    repo = _init_repo(tmp_path)
    (repo / "test_tool.py").write_text(
        "import os\n\n"
        "def specimen():\n"
        "    return os.sep in 'C:\\\\Users\\\\alice'  " + _FIXTURE_COMMENT + "\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "test_tool.py" not in result["posix_path_assumption"]


def test_fixture_marker_admissibility_not_honoured_outside_test_path(tmp_path: Path) -> None:
    """Constraint 1 (negative control): the identical marker, on the
    identical shape, in a file `_is_test_path` does NOT admit (no
    `test_`/`tests/` marker) must still fire -- the marker is never honoured
    in production code, however it is spelled there."""
    repo = _init_repo(tmp_path)
    (repo / "production_tool.py").write_text(
        "import os\n\n"
        "def specimen():\n"
        "    return os.sep in 'C:\\\\Users\\\\alice'  " + _FIXTURE_COMMENT + "\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "production_tool.py" in result["posix_path_assumption"]


def test_fixture_marker_suppresses_only_its_own_line(tmp_path: Path) -> None:
    """Constraint 2 (minimum scope): a marker on one line does not suppress
    a second, unmarked violation elsewhere in the SAME test file -- it is
    not a file-scope grant."""
    repo = _init_repo(tmp_path)
    (repo / "test_tool.py").write_text(
        "import os\n\n"
        "def marked_specimen():\n"
        "    return os.sep in 'C:\\\\Users\\\\alice'  " + _FIXTURE_COMMENT + "\n"
        "\n"
        "def unmarked_finding():\n"
        "    return os.sep in 'C:\\\\Users\\\\bob'\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "test_tool.py" in result["posix_path_assumption"]


def test_check_no_stale_fixture_markers_passes_when_marker_suppresses_a_hit(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "test_tool.py").write_text(
        "import os\n\n"
        "def specimen():\n"
        "    return os.sep in 'C:\\\\Users\\\\alice'  " + _FIXTURE_COMMENT + "\n"
    )
    _commit_all(repo)

    ok, msg = check_no_stale_fixture_markers(repo)

    assert ok is True


def test_check_no_stale_fixture_markers_fails_on_marker_suppressing_nothing(tmp_path: Path) -> None:
    """Constraint 3 (staleness): a marker on a line that produces no finding
    at all -- e.g. ordinary, non-violation-shaped code -- fails red, same
    discipline `check_no_stale_exempt_prefixes` holds `EXEMPT_PREFIXES` to."""
    repo = _init_repo(tmp_path)
    (repo / "test_tool.py").write_text(
        "def specimen():\n"
        "    return 1 + 1  " + _FIXTURE_COMMENT + "\n"
    )
    _commit_all(repo)

    ok, msg = check_no_stale_fixture_markers(repo)

    assert ok is False
    assert "test_tool.py" in msg


def test_check_no_stale_fixture_markers_passes_with_no_markers_declared(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "test_tool.py").write_text("def noop():\n    pass\n")
    _commit_all(repo)

    ok, msg = check_no_stale_fixture_markers(repo)

    assert ok is True


# ---------------------------------------------------------------------------
# Class 5: runtime POSIX permission-bit reasoning.
# ---------------------------------------------------------------------------

def test_scan_detects_os_access_x_ok_bare_name_form(tmp_path: Path) -> None:
    """`from os import X_OK` -> bare-`Name` `X_OK` reference, distinct from
    the `os.X_OK` attribute form already covered above -- both are matched
    by `_is_owner_attr`'s sibling `isinstance(arg, ast.Name)` check."""
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "import os\nfrom os import X_OK\n\n"
        "def check(path):\n    return os.access(path, X_OK)\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" in result["posix_mode_bits"]


def test_scan_detects_os_access_x_ok(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "import os\n\ndef check(p):\n    return os.access(p, os.X_OK)\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" in result["posix_mode_bits"]


def test_scan_detects_os_chmod_with_exec_bit(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "import os\n\ndef make_exec(p):\n    os.chmod(p, 0o755)\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" in result["posix_mode_bits"]


def test_scan_detects_st_mode_exec_bit_test(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "import os\n\ndef is_exec(p):\n    return os.stat(p).st_mode & 0o111 != 0\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" in result["posix_mode_bits"]


def test_scan_detects_stat_module_exec_constant(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "import os\nimport stat\n\ndef make_exec(p):\n    os.chmod(p, stat.S_IRWXU | stat.S_IXGRP)\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" in result["posix_mode_bits"]


def test_scan_does_not_flag_os_chmod_without_exec_bit(tmp_path: Path) -> None:
    """Negative control: 0o644 (rw-r--r--) sets no exec bit -- correct form,
    not a violation."""
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "import os\n\ndef make_readonly(p):\n    os.chmod(p, 0o644)\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" not in result["posix_mode_bits"]


def test_scan_does_not_flag_unrelated_bitand(tmp_path: Path) -> None:
    """Negative control: a bitwise-AND that has nothing to do with
    .st_mode must not trip the detector."""
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "def mask(flags):\n    return flags & 0o111\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" not in result["posix_mode_bits"]


# ---------------------------------------------------------------------------
# Platform-guard recognition (2026-07-28 precision fix): posix_mode_bits and
# path_separator must not fire on code that is structurally unreachable on
# Windows -- that is the correct cross-platform shape, not debt.
# ---------------------------------------------------------------------------

def test_scan_does_not_flag_os_access_inside_nested_if_guard(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "import os\n\n"
        "def check(p):\n"
        "    if os.name != 'nt':\n"
        "        return os.access(p, os.X_OK)\n"
        "    return True\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" not in result["posix_mode_bits"]


def test_scan_does_not_flag_os_access_in_skipif_windows_decorated_function(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "import os\nimport pytest\n\n"
        "@pytest.mark.skipif(os.name == 'nt', reason='no exec bits')\n"
        "def check(p):\n"
        "    return os.access(p, os.X_OK)\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" not in result["posix_mode_bits"]


def test_scan_flags_os_access_under_a_skipif_that_does_not_name_windows(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "import os\nimport pytest\n\n"
        "@pytest.mark.skipif(os.name == 'posix', reason='x')\n"
        "def check(p):\n"
        "    return os.access(p, os.X_OK)\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" in result["posix_mode_bits"]


def test_scan_does_not_flag_os_access_inside_and_chain_guard(tmp_path: Path) -> None:
    """The real shape found in retire-claude-bin.py: the platform check and
    the guarded call are short-circuit operands of the SAME boolean
    expression, not a separate nested If."""
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "import os\n\n"
        "def check(p, suffix):\n"
        "    if os.name != 'nt' and not suffix and not os.access(p, os.X_OK):\n"
        "        return False\n"
        "    return True\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" not in result["posix_mode_bits"]


def test_scan_still_flags_os_access_when_windows_branch_calls_it(tmp_path: Path) -> None:
    """Positive control: if the platform check is inverted so the guarded
    call is in the WINDOWS-only branch, it's real debt -- the guard must
    not blanket-suppress every branch of an if/else."""
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "import os\n\n"
        "def check(p):\n"
        "    if os.name == 'nt':\n"
        "        return os.access(p, os.X_OK)\n"
        "    return True\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" in result["posix_mode_bits"]


def test_scan_does_not_flag_path_separator_replace_inside_guard(tmp_path: Path) -> None:
    """Covers the explicit if/else branch shape (a nested `If.orelse`). The
    sibling bare early-return shape -- `if sys.platform.startswith('win'):
    return p` followed by the guarded code as the NEXT sibling statement, no
    `else:` -- is covered separately by
    test_scan_does_not_flag_path_separator_replace_after_bare_early_return_guard
    (closed 2026-08-13, see `_is_windows_guarded`'s own docstring)."""
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "import sys\n\n"
        "def norm(p):\n"
        "    if sys.platform.startswith('win'):\n"
        "        return p\n"
        "    else:\n"
        "        return p.replace('/', '\\\\')\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" not in result["path_separator"]


def test_scan_does_not_flag_path_separator_replace_after_bare_early_return_guard(tmp_path: Path) -> None:
    """2026-08-13 gap closure: the bare, `else:`-less early-return guard
    clause (`if sys.platform.startswith('win'): return p` followed by the
    guarded code as the next SIBLING statement, not a nested `If.orelse`)
    must now be recognized -- this is the exact shape AC6 named."""
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "import sys\n\n"
        "def norm(p):\n"
        "    if sys.platform.startswith('win'):\n"
        "        return p\n"
        "    return p.replace('/', '\\\\')\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" not in result["path_separator"]


def test_scan_still_flags_bare_early_return_with_unrecognized_windows_test(tmp_path: Path) -> None:
    """False-negative control: a bare, else-less early-return guard clause
    that is structurally IDENTICAL to the now-recognized shape, except its
    test is a project-local wrapper function rather than one of
    `_branch_windows_status`'s recognized os.name/sys.platform/
    platform.system() forms. This must still fire -- if it silently stopped
    firing, the 2026-08-13 fix would have widened past its stated scope
    (recognizing the SHAPE only when the TEST is a known windows-test) into
    treating any bare early return as a platform guard, which would hide
    genuinely unguarded code behind an unrelated conditional.

    2026-08-14 (C1): the fixture shape was `path_separator`'s `.replace('/',
    '\\\\')` arm, dropped outright that day (see
    `test_scan_does_not_flag_path_separator_replace_normalization_hack`'s
    docstring); re-expressed on `posix_path_assumption`'s `os.sep`-compared
    shape, which shares the exact same `_is_windows_guarded` call site and
    guard-recognition contract, to keep exercising this guard-recognition
    scenario on a class that still detects anything."""
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "import os\n\n"
        "def _host_is_windows():\n"
        "    raise NotImplementedError\n\n"
        "def norm(p):\n"
        "    if not _host_is_windows():\n"
        "        return p\n"
        "    return p == os.sep\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" in result["posix_path_assumption"]


def test_scan_still_flags_bare_early_return_guard_whose_body_does_not_exit(tmp_path: Path) -> None:
    """False-negative control: a bare, else-less `if <windows-test>:` clause
    whose body does NOT unconditionally exit (no return/raise/sys.exit) does
    not actually make the following sibling statement unreachable on
    Windows, so it must still fire. Proves `_block_always_exits` is load-
    bearing, not decorative.

    2026-08-14 (C1): re-expressed on `posix_path_assumption`'s `os.sep`
    shape -- see the sibling test's docstring above for why."""
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "import sys\nimport os\n\n"
        "def norm(p):\n"
        "    if sys.platform.startswith('win'):\n"
        "        print('on windows')\n"
        "    return p == os.sep\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" in result["posix_path_assumption"]


def test_scan_still_flags_ungated_os_access(tmp_path: Path) -> None:
    """Positive control: the original unguarded fixture must still fire --
    the platform-guard fix narrows the detector, it must not disable it."""
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "import os\n\ndef check(p):\n    return os.access(p, os.X_OK)\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" in result["posix_mode_bits"]


# ---------------------------------------------------------------------------
# Report-only class: unresolved_cross_path.
# ---------------------------------------------------------------------------

def test_scan_detects_unresolved_cross_path_current_machine_home_macos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A literal matching THIS machine's operator-home (macOS shape) is the
    class's genuine subject -- narrowed 2026-08-13, Q2.1 ruling."""
    monkeypatch.setenv("HOME", "/Users/alice")
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        'def default_root():\n    return "/Users/alice/repo"\n'
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" in result["unresolved_cross_path"]


def test_scan_does_not_flag_synthetic_home_literal_off_current_machine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A synthetic `/Users/alice` fixture literal that does NOT match the
    CURRENT machine's own `$HOME` is test data, not a leak -- the narrowing
    this ruling adds, distinct from the drive-letter drop. Same shape as
    `test_scan_detects_unresolved_cross_path_current_machine_home_macos`
    except `$HOME` is a different user, proving the current-machine
    discrimination actually gates the finding."""
    monkeypatch.setenv("HOME", "/Users/bob")
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        'def default_root():\n    return "/Users/alice/repo"\n'
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" not in result["unresolved_cross_path"]


def test_scan_does_not_flag_windows_drive_letter_literal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The `<drive-letter>:[\\/]` arm was DROPPED ENTIRELY 2026-08-13
    (Q2.1 ruling): a live re-measurement found it responsible for 127/178
    findings, almost all this repo's own correct Windows-portability code
    (`pyresolve.py`'s interpreter-discovery ladder, `break_glass.py`'s
    Windows temp-path syntax recognition) being flagged for existing.
    `$HOME` is pinned to the literal's own value so this negative result
    is provably about the drive-letter drop, not an accidental miss on the
    current-machine-home narrowing."""
    monkeypatch.setenv("HOME", "C:\\Users\\alice")
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        'def default_root():\n    return "C:\\\\Users\\\\alice\\\\repo"\n'
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" not in result["unresolved_cross_path"]


def test_scan_does_not_flag_settings_home_resolved_path(tmp_path: Path) -> None:
    """Negative control: resolving via COORDINATOR_SETTINGS_HOME / os.environ
    is the fix -- no hardcoded cross-machine literal appears in the AST."""
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "import os\n\n"
        "def settings_home():\n"
        "    return os.environ.get('COORDINATOR_SETTINGS_HOME') or "
        "os.path.join(os.path.expanduser('~'), '.agent-coordinator-settings')\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" not in result["unresolved_cross_path"]


def test_scan_does_not_flag_cross_path_literal_in_docstring(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Negative control: a documented example path in a module docstring is
    documentation, not a hardcoded runtime assumption. `$HOME` is pinned to
    match the literal so this is a genuine test of the docstring exclusion,
    not an incidental miss from the current-machine-home narrowing."""
    monkeypatch.setenv("HOME", "/Users/alice")
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        '"""Example: /Users/alice/repo/file.txt is the macOS layout."""\n'
        "\n\ndef noop():\n    pass\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" not in result["unresolved_cross_path"]


def test_scan_detects_unresolved_cross_path_current_machine_home_linux(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A literal matching THIS machine's operator-home (Linux shape)."""
    monkeypatch.setenv("HOME", "/home/alice")
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        'def default_root():\n    return "/home/alice/repo"\n'
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" in result["unresolved_cross_path"]


def test_scan_does_not_flag_unc_share_literal(tmp_path: Path) -> None:
    """UNC (`\\\\server\\share`) is not a home-rooted literal and was never
    part of the narrowed, kept "home-rooted arm" (Q2.1 ruling) -- it never
    starts with a `$HOME` value either, so it cannot pass the
    current-machine narrowing regardless."""
    repo = _init_repo(tmp_path)
    literal = repr(r"\\server\share\repo")
    (repo / "tool.py").write_text(f"def default_root():\n    return {literal}\n")
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" not in result["unresolved_cross_path"]


def test_scan_does_not_flag_url_with_single_letter_looking_scheme(tmp_path: Path) -> None:
    """Negative control: a naive UNANCHORED `[A-Za-z]:[/\\\\]` matches the
    "s:" inside "https://" -- a drive-letter false-positive this fleet has
    hit before. The detector's pattern is anchored to the absolute start of
    the string (`^`, no re.MULTILINE), so it requires the constant to
    ITSELF begin with a single letter, colon, slash -- no real URL scheme
    is one character, so a full URL string must never fire."""
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        'def endpoint():\n    return "https://example.com/api/v1"\n'
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" not in result["unresolved_cross_path"]


def test_scan_does_not_flag_short_scheme_url_variants(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "def endpoints():\n"
        '    a = "ws://localhost:9000"\n'
        '    b = "s3://bucket/key"\n'
        '    return a, b\n'
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" not in result["unresolved_cross_path"]


# ---------------------------------------------------------------------------
# Report-only class: unclassified residual.
# ---------------------------------------------------------------------------

def test_scan_detects_unclassified_os_fork(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "import os\n\ndef spawn():\n    return os.fork()\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" in result["unclassified"]


def test_scan_detects_unclassified_posix_signal(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "import signal\n\ndef handler():\n    return signal.SIGHUP\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" in result["unclassified"]


@pytest.mark.parametrize(
    "call_expr",
    [
        "os.uname()",
        "os.geteuid()",
        "os.getegid()",
        "os.setuid(0)",
        "os.setgid(0)",
        "pwd.getpwnam('root')",
        "pwd.getpwuid(0)",
        "grp.getgrnam('root')",
        "grp.getgrgid(0)",
    ],
)
def test_scan_detects_unclassified_call_targets_beyond_os_fork(tmp_path: Path, call_expr) -> None:
    """`_UNCLASSIFIED_CALL_TARGETS` had every entry beyond `os.fork` with
    zero fixture coverage -- each of these is one of the untested arms
    (review 2026-07-28 Finding 4)."""
    repo = _init_repo(tmp_path)
    module = call_expr.split(".", 1)[0]
    (repo / "tool.py").write_text(
        f"import {module}\n\ndef call():\n    return {call_expr}\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" in result["unclassified"]


@pytest.mark.parametrize("signal_name", ["SIGUSR1", "SIGUSR2", "SIGCHLD"])
def test_scan_detects_unclassified_signal_names_beyond_sighup(tmp_path: Path, signal_name) -> None:
    """`_UNCLASSIFIED_SIGNAL_NAMES` had only `SIGHUP` exercised -- the other
    three names were untested detector arms (review 2026-07-28 Finding 4)."""
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        f"import signal\n\ndef handler():\n    return signal.{signal_name}\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" in result["unclassified"]


def test_scan_detects_unclassified_hardcoded_tmp(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        'def scratch():\n    return "/tmp/scratch.txt"\n'
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" in result["unclassified"]


def test_scan_does_not_flag_tempfile_gettempdir(tmp_path: Path) -> None:
    """Negative control: tempfile.gettempdir() is the fix, not a
    violation -- no hardcoded /tmp/ literal appears in the AST."""
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "import tempfile\n\ndef scratch():\n    return tempfile.gettempdir()\n"
    )
    _commit_all(repo)

    result = scan(repo)

    assert "tool.py" not in result["unclassified"]


# ---------------------------------------------------------------------------
# Report-only contract: never gates the build.
# ---------------------------------------------------------------------------

def test_report_only_classes_never_fail_check_against_baseline(tmp_path: Path) -> None:
    """A report-only violation with NOTHING in the baseline must still
    report ok=True -- report-only classes are scanned/printed but never
    gate check_against_baseline.

    Uses `unclassified` (a `/tmp/`-prefixed literal), not
    `unresolved_cross_path` -- that class was promoted to BLOCKING
    2026-08-13 (Q2.1 ruling) and is `unclassified`'s only remaining
    report-only sibling."""
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        'def default_root():\n    return "/tmp/scratch/repo"\n'
    )
    _commit_all(repo)

    baseline_path = repo / "state" / "posix-exec-baseline.json"  # absent

    ok, msg = check_against_baseline(repo, baseline_path)

    assert ok is True
    assert "tool.py" in msg  # still visible in the report-only summary
    assert "unclassified" in msg


def test_report_only_classes_excluded_from_baseline_growth_check(tmp_path: Path) -> None:
    """Growing a report-only class's count between scans must never trip
    assert_baseline_not_grown -- only the blocking CLASSES are diffed, and
    report-only classes are never persisted into the baseline file at all.

    Uses `unclassified`, not `unresolved_cross_path` -- see
    `test_report_only_classes_never_fail_check_against_baseline`'s
    docstring for why."""
    repo = _init_repo(tmp_path)
    baseline_dir = repo / "state"
    baseline_dir.mkdir()
    baseline_path = baseline_dir / "posix-exec-baseline.json"
    baseline_path.write_text(json.dumps({cls: [] for cls in CLASSES}))
    _commit_all(repo, "introduce baseline")

    # Baseline file has no report-only keys at all -- adding one, even a
    # populated list under a report-only class name, must not read as growth
    # because assert_baseline_not_grown only inspects CLASSES.
    widened = {cls: [] for cls in CLASSES}
    widened["unclassified"] = ["new-finding.py"]
    baseline_path.write_text(json.dumps(widened))

    ok, msg = assert_baseline_not_grown(repo, "state/posix-exec-baseline.json")

    assert ok is True


def test_unresolved_cross_path_is_not_report_only() -> None:
    """Anti-regrowth lock (2026-08-13, Q2.1 ruling): `unresolved_cross_path`
    was promoted to BLOCKING (`CLASSES`) and MUST NOT be in
    `REPORT_ONLY_CLASSES`. Nothing procedural stops a future author
    demoting it back to report-only the way it lived for two weeks
    unread -- this assertion is the artifact that does: a demotion fails
    this test red instead of merging quietly."""
    assert "unresolved_cross_path" in CLASSES
    assert "unresolved_cross_path" not in REPORT_ONLY_CLASSES


def test_scan_returns_every_class(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "unrelated.txt").write_text("nothing to see here\n")
    _commit_all(repo)

    result = scan(repo)

    assert set(result.keys()) == set(ALL_CLASSES)
    assert (
        set(CLASSES) | set(REPORT_ONLY_CLASSES) | set(TIER_A_CLASSES) | set(IMPLICIT_ENCODING_CLASSES)
        == set(ALL_CLASSES)
    )


# ---------------------------------------------------------------------------
# Ratchet: check_against_baseline.
# ---------------------------------------------------------------------------

def test_check_against_baseline_reds_on_new_violation_with_empty_baseline(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "tool.sh").write_text("#!/usr/bin/env bash\n")
    _commit_all(repo)

    baseline_path = repo / "state" / "posix-exec-baseline.json"

    ok, msg = check_against_baseline(repo, baseline_path)

    assert ok is False
    assert "tool.sh" in msg
    assert "NEW POSIX-exec-assumption violation" in msg


def test_check_against_baseline_leads_with_early_return_escape_for_guard_aware_classes(tmp_path: Path) -> None:
    """Design-as-offers (PM ask): a NEW posix_mode_bits/path_separator
    violation's failure message must LEAD with the known early-return-gap
    EXEMPTIONS escape, not just the generic port-away-from-POSIX text --
    an author hitting the rare false positive should see "known gap, named
    exit" before anything else."""
    repo = _init_repo(tmp_path)
    (repo / "tool.py").write_text(
        "import os\n\ndef check(p):\n    return os.access(p, os.X_OK)\n"
    )
    _commit_all(repo)

    baseline_path = repo / "state" / "posix-exec-baseline.json"

    ok, msg = check_against_baseline(repo, baseline_path)

    assert ok is False
    idx_escape = msg.find("IS recognized by `_is_windows_guarded()`")
    idx_generic_fix = msg.find("Fix: port posix mode bits")
    assert idx_escape != -1 and idx_generic_fix != -1
    assert idx_escape < idx_generic_fix, "the EXEMPTIONS escape must come BEFORE the generic fix text"


def test_check_against_baseline_does_not_lead_with_escape_for_non_guard_aware_classes(tmp_path: Path) -> None:
    """Negative control: env_shebang (no platform-guard concept at all)
    must not get the early-return escape hint -- it's specific to the two
    AST-scanned classes that actually have a recognized guard gap."""
    repo = _init_repo(tmp_path)
    (repo / "tool.sh").write_text("#!/usr/bin/env bash\n")
    _commit_all(repo)

    baseline_path = repo / "state" / "posix-exec-baseline.json"

    ok, msg = check_against_baseline(repo, baseline_path)

    assert ok is False
    assert "IS recognized by `_is_windows_guarded()`" not in msg


def test_check_against_baseline_passes_when_violation_is_baselined(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "tool.sh").write_text("#!/usr/bin/env bash\n")
    _commit_all(repo)

    baseline_dir = repo / "state"
    baseline_dir.mkdir()
    baseline_path = baseline_dir / "posix-exec-baseline.json"
    baseline_path.write_text(
        json.dumps({cls: (["tool.sh"] if cls == "env_shebang" else []) for cls in CLASSES})
    )

    ok, msg = check_against_baseline(repo, baseline_path)

    assert ok is True
    assert "OK" in msg


def test_check_against_baseline_reds_on_violation_outside_baselined_set(tmp_path: Path) -> None:
    """A NEW violation must fail even when OTHER violations are baselined --
    the ratchet is per-violation, not a total-count threshold."""
    repo = _init_repo(tmp_path)
    (repo / "old.sh").write_text("#!/usr/bin/env bash\n")
    (repo / "new.sh").write_text("#!/usr/bin/env bash\n")
    _commit_all(repo)

    baseline_dir = repo / "state"
    baseline_dir.mkdir()
    baseline_path = baseline_dir / "posix-exec-baseline.json"
    baseline_path.write_text(
        json.dumps({cls: (["old.sh"] if cls == "env_shebang" else []) for cls in CLASSES})
    )

    ok, msg = check_against_baseline(repo, baseline_path)

    assert ok is False
    assert "- new.sh" in msg
    assert "- old.sh" not in msg


# ---------------------------------------------------------------------------
# Append-forbidden: assert_baseline_not_grown.
# ---------------------------------------------------------------------------

def test_assert_baseline_not_grown_passes_on_first_introduction(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    baseline_dir = repo / "state"
    baseline_dir.mkdir()
    baseline_path = baseline_dir / "posix-exec-baseline.json"
    baseline_path.write_text(json.dumps({cls: [] for cls in CLASSES}))
    # Deliberately NOT committed -- first introduction, no HEAD to diff against.

    ok, msg = assert_baseline_not_grown(repo, "state/posix-exec-baseline.json")

    assert ok is True
    assert "first introduction" in msg


def test_assert_baseline_not_grown_reds_when_baseline_widened(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    baseline_dir = repo / "state"
    baseline_dir.mkdir()
    baseline_path = baseline_dir / "posix-exec-baseline.json"
    baseline_path.write_text(json.dumps({cls: [] for cls in CLASSES}))
    _commit_all(repo, "introduce baseline")

    # Simulate a maintainer widening the baseline to hide a new violation.
    widened = {cls: [] for cls in CLASSES}
    widened["env_shebang"] = ["sneaky-new-violation.sh"]
    baseline_path.write_text(json.dumps(widened))

    ok, msg = assert_baseline_not_grown(repo, "state/posix-exec-baseline.json")

    assert ok is False
    assert "BASELINE GREW" in msg
    assert "sneaky-new-violation.sh" in msg


def test_assert_baseline_not_grown_reds_even_after_widening_is_committed(tmp_path: Path) -> None:
    """Proves the fix for the 2026-07-28 review finding: a `HEAD`-relative
    diff is structurally unable to catch a widening once it has landed in
    its own commit, because at that point `current == HEAD` trivially. This
    test COMMITS the widening (unlike
    test_assert_baseline_not_grown_reds_when_baseline_widened, which leaves
    it uncommitted) -- against the pre-fix `git show HEAD:...` comparison
    this fails to detect anything (`ok` comes back True), and only the
    fixed introducing-commit anchor (`_baseline_introducing_sha`) still
    catches it."""
    repo = _init_repo(tmp_path)
    baseline_dir = repo / "state"
    baseline_dir.mkdir()
    baseline_path = baseline_dir / "posix-exec-baseline.json"
    baseline_path.write_text(json.dumps({cls: [] for cls in CLASSES}))
    _commit_all(repo, "introduce baseline")  # the fixed anchor commit

    widened = {cls: [] for cls in CLASSES}
    widened["env_shebang"] = ["sneaky-new-violation.sh"]
    baseline_path.write_text(json.dumps(widened))
    _commit_all(repo, "widen baseline (regression hidden here)")  # HEAD moves past it

    ok, msg = assert_baseline_not_grown(repo, "state/posix-exec-baseline.json")

    assert ok is False
    assert "BASELINE GREW" in msg
    assert "sneaky-new-violation.sh" in msg


def test_assert_baseline_not_grown_honors_explicit_frozen_as_of_sha_override(tmp_path: Path) -> None:
    """An explicit `_frozen_as_of_sha` metadata key re-anchors the growth
    check to that commit instead of the file's original introducing commit
    -- the re-freeze mechanism landing this fix used on both repos' real
    baselines (see module docstring § Anchor choice) to avoid retroactively
    flagging pre-fix historical growth that predates the mechanism actually
    working."""
    repo = _init_repo(tmp_path)
    baseline_dir = repo / "state"
    baseline_dir.mkdir()
    baseline_path = baseline_dir / "posix-exec-baseline.json"
    baseline_path.write_text(json.dumps({cls: [] for cls in CLASSES}))
    _commit_all(repo, "introduce baseline")

    # Simulate pre-existing (pre-fix) growth that already landed, unnoticed,
    # in an earlier commit -- this would be flagged as "grown" if the
    # introducing commit were used as the anchor.
    already_grown = {cls: [] for cls in CLASSES}
    already_grown["env_shebang"] = ["old-pre-fix-debt.sh"]
    baseline_path.write_text(json.dumps(already_grown))
    _commit_all(repo, "pre-fix growth, now to be re-frozen")
    reanchor_sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True, text=True, check=True,
        creationflags=_NO_WINDOW,
    ).stdout.strip()

    # Record the explicit re-freeze point and commit it.
    with_anchor = dict(already_grown)
    with_anchor["_frozen_as_of_sha"] = reanchor_sha
    baseline_path.write_text(json.dumps(with_anchor))
    _commit_all(repo, "record re-freeze anchor")

    # No NEW growth since the re-freeze point -- must pass.
    ok, msg = assert_baseline_not_grown(repo, "state/posix-exec-baseline.json")
    assert ok is True

    # Genuine new growth AFTER the re-freeze point must still be caught.
    further_widened = dict(with_anchor)
    further_widened["env_shebang"] = further_widened["env_shebang"] + ["new-sneaky-violation.sh"]
    baseline_path.write_text(json.dumps(further_widened))
    _commit_all(repo, "widen again after re-freeze")

    ok, msg = assert_baseline_not_grown(repo, "state/posix-exec-baseline.json")
    assert ok is False
    assert "new-sneaky-violation.sh" in msg
    assert "old-pre-fix-debt.sh" not in msg


def test_assert_baseline_not_grown_passes_when_baseline_shrinks(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    baseline_dir = repo / "state"
    baseline_dir.mkdir()
    baseline_path = baseline_dir / "posix-exec-baseline.json"
    baseline_path.write_text(
        json.dumps({cls: (["fixed-me.sh"] if cls == "env_shebang" else []) for cls in CLASSES})
    )
    _commit_all(repo, "introduce baseline")

    # Simulate the violation getting fixed and removed from the baseline.
    baseline_path.write_text(json.dumps({cls: [] for cls in CLASSES}))

    ok, msg = assert_baseline_not_grown(repo, "state/posix-exec-baseline.json")

    assert ok is True


def test_assert_baseline_not_grown_passes_when_baseline_file_absent(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "unrelated.txt").write_text("no baseline file in this repo\n")
    _commit_all(repo, "repo with no baseline file at all")

    ok, msg = assert_baseline_not_grown(repo, "state/posix-exec-baseline.json")

    assert ok is True


# ---------------------------------------------------------------------------
# EXEMPTIONS are repo-scoped: an exemption granted for repo A must never
# exempt the same relpath in repo B. Before 2026-08-03 the dict was keyed by
# bare relpath and `scan()` subtracted it regardless of which root was being
# scanned -- a fleet-global over-exemption that silently hid a sibling repo's
# genuinely-defective file at, e.g., `coordinator/scripts/setup.py`.
# ---------------------------------------------------------------------------

_EXEMPTED_IN_AGENT_KLABAUTER = "coordinator/bin/plan-tasks-resolve"


def _seed_identity(repo: Path, identity: "str | None") -> None:
    """Give `repo` the `origin` remote `repo_key_for_root` keys on."""
    if identity:
        _git(repo, "remote", "add", "origin", f"git@github.com:example-org/{identity}.git")


def _repo_named(tmp_path: Path, dir_name: str, identity: "str | None" = None) -> Path:
    """A git repo in a caller-chosen folder whose `origin` remote names the
    repo identity (default: the folder name; `""` seeds no remote), seeded with
    two identical env-shebang mode-755 files: one at a relpath agent-klabauter
    holds an exemption for, one at a relpath no repo holds an exemption for
    (the in-fixture control)."""
    repo = tmp_path / dir_name
    (repo / "coordinator" / "scripts").mkdir(parents=True)
    (repo / "coordinator" / "bin").mkdir(parents=True)
    _git(repo, "init", "-q")
    _seed_identity(repo, dir_name if identity is None else identity)
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    exec_paths = (_EXEMPTED_IN_AGENT_KLABAUTER, "coordinator/scripts/control.py")
    for relpath in exec_paths:
        (repo / relpath).write_text("#!/usr/bin/env python3\nprint('hi')\n")
    _commit_all(repo, exec_paths=exec_paths)
    return repo


def test_exemption_granted_for_one_repo_does_not_exempt_that_relpath_in_another(tmp_path: Path) -> None:
    """The break-class case: a sibling repo's own defective file at a relpath
    agent-klabauter happens to hold an exemption for must still be REPORTED."""
    sibling = _repo_named(tmp_path, "some-unrelated-sibling")

    result = scan(sibling)

    assert repo_key_for_root(sibling) == "some_unrelated_sibling"
    assert _EXEMPTED_IN_AGENT_KLABAUTER in result["env_shebang"]
    assert _EXEMPTED_IN_AGENT_KLABAUTER in result["mode_100755"]


def test_renamed_clone_scans_identically_to_the_canonically_named_one(tmp_path: Path) -> None:
    """The key is the repo's remote identity, never its folder name: the same
    agent-klabauter repo under an unrelated folder keeps every exemption."""
    canonical = _repo_named(tmp_path, "agent-klabauter")
    renamed = _repo_named(tmp_path, "clV", identity="agent-klabauter")

    assert repo_key_for_root(renamed) == REPO_PROJECT_MAKIMA
    assert scan(renamed) == scan(canonical)
    assert _EXEMPTED_IN_AGENT_KLABAUTER not in scan(renamed)["env_shebang"]
    assert _exempt_prefixes_for(renamed) == _exempt_prefixes_for(canonical)


def _exempt_prefixes_for(repo: Path) -> dict[str, str]:
    return check_posix_exec_assumptions._exempt_prefixes(repo_key_for_root(repo), repo)


def test_folder_named_like_a_repo_without_that_identity_gets_no_grants(tmp_path: Path) -> None:
    """Both sides of the decision: a folder called agent-klabauter whose remote
    is another repo is not agent-klabauter."""
    impostor = _repo_named(tmp_path, "agent-klabauter", identity="some-unrelated-sibling")

    assert repo_key_for_root(impostor) == "some_unrelated_sibling"
    assert _EXEMPTED_IN_AGENT_KLABAUTER in scan(impostor)["env_shebang"]


def test_no_remote_falls_back_to_the_empty_key_and_over_reports(tmp_path: Path) -> None:
    """No remote, no identity: the documented fallback is the grant-less empty
    key, so the guard over-reports rather than silently exempting."""
    bare = _repo_named(tmp_path, "agent-klabauter", identity="")

    assert repo_key_for_root(bare) == ""
    assert _EXEMPTED_IN_AGENT_KLABAUTER in scan(bare)["env_shebang"]


@pytest.mark.parametrize(
    "url",
    [
        "git@github.com:dbc-oduffy/agent-klabauter.git",
        "https://github.com/dbc-oduffy/agent-klabauter",
        "https://github.com/dbc-oduffy/Project-Agent-Klabauter.git/",
        "..\\repos\\agent-klabauter.git",
    ],
)
def test_remote_url_shapes_all_derive_the_same_key(tmp_path: Path, url) -> None:
    repo = tmp_path / "anything"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "remote", "add", "origin", url)

    assert repo_key_for_root(repo) == REPO_PROJECT_MAKIMA


def test_origin_wins_over_other_remotes(tmp_path: Path) -> None:
    repo = tmp_path / "anything"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "remote", "add", "upstream", "git@github.com:x/other.git")
    _git(repo, "remote", "add", "origin", "git@github.com:x/agent-klabauter.git")

    assert repo_key_for_root(repo) == REPO_PROJECT_MAKIMA


def test_scan_both_matches_two_independent_scans_on_both_sides_of_the_exemption(tmp_path: Path) -> None:
    """`scan_both` shares one walk between the exempted and un-exempted
    views: the exempted view hides the grant, the raw view shows it, and each
    equals the standalone `scan` call."""
    agent_klabauter_like = _repo_named(tmp_path, "agent-klabauter")

    exempted, raw = check_posix_exec_assumptions.scan_both(agent_klabauter_like)

    assert exempted == scan(agent_klabauter_like)
    assert raw == scan(agent_klabauter_like, apply_exemptions=False)
    assert _EXEMPTED_IN_AGENT_KLABAUTER not in exempted["env_shebang"]
    assert _EXEMPTED_IN_AGENT_KLABAUTER in raw["env_shebang"]


def test_exemption_granted_for_one_repo_still_applies_in_that_repo(tmp_path: Path) -> None:
    """The other half of the pair: repo-scoping must not silently revoke the
    grant in the repo it was actually granted for. The control file at a
    non-exempted relpath proves the detector still fires in this fixture."""
    agent_klabauter_like = _repo_named(tmp_path, "agent-klabauter")

    result = scan(agent_klabauter_like)

    assert repo_key_for_root(agent_klabauter_like) == REPO_PROJECT_MAKIMA
    assert _EXEMPTED_IN_AGENT_KLABAUTER not in result["env_shebang"]
    assert _EXEMPTED_IN_AGENT_KLABAUTER not in result["mode_100755"]
    assert "coordinator/scripts/control.py" in result["env_shebang"]
    assert "coordinator/scripts/control.py" in result["mode_100755"]


def test_every_exemption_repo_key_is_a_canonical_fleet_repo_key() -> None:
    """Repo keys are the fleet's `repos.<key>` machine-local vocabulary, not
    a private spelling -- a key that is not the normalized form of some clone
    directory name would be silently inert (it can never match a scanned
    root), which is the failure mode repo-scoping exists to prevent."""
    for cls, per_repo in EXEMPTIONS.items():
        for repo_key in per_repo:
            assert repo_key == _normalize_repo_key(repo_key), (
                f"EXEMPTIONS[{cls!r}] key {repo_key!r} is not a normalized "
                "fleet repo key and can never match a scanned root"
            )


def test_every_exemption_carries_a_written_reason() -> None:
    """Same bar as EXEMPT_PREFIXES' analogous
    `test_every_exempt_prefix_carries_a_written_reason`: a per-file grant
    must state which admission test it passes, not merely exist."""
    for cls, per_repo in EXEMPTIONS.items():
        for repo_key, relpaths in per_repo.items():
            for relpath, reason in relpaths.items():
                assert isinstance(reason, str) and len(reason.split()) >= 25, (
                    f"EXEMPTIONS[{cls!r}][{repo_key!r}][{relpath!r}] needs a "
                    f"real reason, got {reason!r}"
                )


def test_module_docstring_states_the_third_admission_test() -> None:
    """The permanent-artifact-shape-irreducibility admission test
    (2026-08-13 eng-director ruling) must be discoverable in the module's
    own docstring, the same place the two-leg-pair and EXEMPT_PREFIXES
    admission tests already live -- not merely in a comment beside one
    dict entry, where a future reader granting a fourth row would never
    find it."""
    doc = " ".join(check_posix_exec_assumptions.__doc__.split())
    assert "permanent artifact-shape irreducibility" in doc
    assert "restatement" in doc.lower()
    assert "elimination-target" in doc.lower()
    assert "standing reduction target" in doc


@pytest.fixture(scope="session")
def real_tree_scans() -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """`(exempted, raw)` scans of THIS repo from one walk, shared by every
    `test_real_tree_*` test in the session."""
    return check_posix_exec_assumptions.scan_both(_REPO_ROOT)


def test_real_tree_every_agent_klabauter_exemption_is_actually_subtracted(real_tree_scans) -> None:
    """Repo-scoping must leave agent-klabauter's OWN scan result unchanged:
    every relpath exempted under the agent_klabauter key is still invisible in
    a real-tree scan of this repo. Guards the ratchet from the other side to
    `test_real_tree_ratchets_clean_against_committed_baseline` -- that test
    would also catch a lost exemption, but only as an opaque 'new violation'
    count, never naming repo-scoping as the cause."""
    result, _raw = real_tree_scans

    for cls, per_repo in EXEMPTIONS.items():
        for relpath in per_repo.get(REPO_PROJECT_MAKIMA, {}):
            assert relpath not in result[cls], (
                f"{relpath} is exempted for agent_klabauter in class {cls} but "
                "appears in this repo's own scan -- the exemption was lost"
            )


# ---------------------------------------------------------------------------
# Real-tree wiring: this repo's own committed baseline must ratchet clean.
# ---------------------------------------------------------------------------

def test_real_tree_ratchets_clean_against_committed_baseline(real_tree_scans) -> None:
    """Wiring proof for agent-klabauter's own test tier: scanning THIS repo
    against its own committed state/posix-exec-baseline.json must currently
    pass (no new violations beyond what the baseline enumerates) and the
    baseline itself must not have grown relative to HEAD.

    If this test ever fails, it means either (a) a genuinely new POSIX-exec
    violation landed and needs fixing (or, rarely, a named EXEMPTIONS entry),
    or (b) the baseline file was hand-widened -- see the printed message for
    which."""
    baseline_path = _REPO_ROOT / "state" / "posix-exec-baseline.json"
    if not baseline_path.is_file():
        pytest.fail(
            f"{baseline_path} is missing -- the ratchet has nothing to check "
            "against; regenerate it via check_posix_exec_assumptions.scan()."
        )

    ok, msg = check_against_baseline(
        _REPO_ROOT, baseline_path, precomputed=real_tree_scans[0]
    )
    assert ok, msg

    grown_ok, grown_msg = assert_baseline_not_grown(
        _REPO_ROOT, "state/posix-exec-baseline.json"
    )
    assert grown_ok, grown_msg


# ---------------------------------------------------------------------------
# EXEMPT_PREFIXES: directory-scope exclusion for verbatim-preserved foreign
# trees and frozen evidence snapshots. Built 2026-08-03 as the mechanism
# _M8_REVIEW_TRAIL_SNAPSHOT_REASON's own text had named as the correct remedy
# to hand-listing one snapshot file at a time.
# ---------------------------------------------------------------------------

_AGENT_KLABAUTER_PREFIX = "dist/mirror-native/"
_DOE_PREFIX = "state/review-trail/diffs/m8-baseline/"

#: A file that trips several PREFIX_EXCLUDABLE classes at once (env_shebang,
#: posix_path_assumption, implicit_encoding) -- one specimen proving the
#: exclusion is wholesale, not per-class. Was a `path_separator`-tripping
#: `.replace('/', '\\\\')` shape before 2026-08-14 (C1); that arm was
#: dropped outright (see `test_scan_does_not_flag_path_separator_replace_
#: normalization_hack`'s docstring), so this specimen now uses the
#: `posix_path_assumption` shape (`os.sep` compared against a path) to keep
#: exercising an AST-detected class alongside env_shebang/implicit_encoding.
_MULTI_CLASS_VIOLATOR = (
    "#!/usr/bin/env python3\n"
    "import os\n"
    "def norm(p):\n"
    "    return p == os.sep\n"
    "def read(p):\n"
    "    return open(p).read()\n"
)


def _repo_with_preserved_tree(tmp_path: Path, dir_name: str, prefix: str) -> Path:
    """A git repo whose `origin` remote names the identity `dir_name` (what
    `repo_key_for_root` reads), seeded with two byte-identical violating
    files: one INSIDE the preserved-tree prefix, one at a deliberately
    similar-looking sibling path just OUTSIDE it."""
    repo = tmp_path / dir_name
    inside = repo / f"{prefix}nested/check-thing.py"
    outside = repo / f"{prefix.rstrip('/')}-scratch/check-thing.py"
    for target in (inside, outside):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(_MULTI_CLASS_VIOLATOR, encoding="utf-8")
    _git(repo, "init", "-q")
    _seed_identity(repo, dir_name)
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _commit_all(repo)
    return repo


def test_prefix_exclusion_hides_a_preserved_tree_from_every_non_tier_a_class(tmp_path: Path) -> None:
    """The 8 klabauter CI scripts' shape: a verbatim foreign tree trips
    env_shebang (and path_separator, and implicit_encoding) in files nobody
    here may edit. One prefix must cover all of it -- that wholesale property
    is the whole point over hand-listing per file per class."""
    repo = _repo_with_preserved_tree(tmp_path, "agent-klabauter", _AGENT_KLABAUTER_PREFIX)
    inside = f"{_AGENT_KLABAUTER_PREFIX}nested/check-thing.py"

    result = scan(repo)

    assert repo_key_for_root(repo) == REPO_PROJECT_MAKIMA
    for cls in PREFIX_EXCLUDABLE_CLASSES:
        assert inside not in result[cls], f"{inside} leaked into class {cls}"


def test_prefix_exclusion_does_not_swallow_a_similarly_named_sibling_path(tmp_path: Path) -> None:
    """The narrowness proof, and why every prefix must end in `/`: a
    non-snapshot file one character outside the preserved tree
    (`...-scratch/`) is ordinary live code and stays fully visible. Without
    the trailing slash a bare `startswith` would swallow it silently."""
    repo = _repo_with_preserved_tree(tmp_path, "agent-klabauter", _AGENT_KLABAUTER_PREFIX)
    outside = f"{_AGENT_KLABAUTER_PREFIX.rstrip('/')}-scratch/check-thing.py"

    result = scan(repo)

    assert outside in result["env_shebang"]
    assert outside in result["posix_path_assumption"]
    assert outside in result["implicit_encoding"]
    assert not is_prefix_excluded(outside, REPO_PROJECT_MAKIMA)


def test_prefix_exclusion_never_suppresses_tier_a_checkout_breakers(tmp_path: Path) -> None:
    """The deliberate scope limit: a MAX_PATH-busting path inside a frozen
    snapshot tree still breaks `git clone` on Windows for the WHOLE repo. That
    failure is about the repo, not about the file's own executability, so no
    argument about the content being un-editable evidence changes it -- Tier A
    is outside PREFIX_EXCLUDABLE_CLASSES."""
    repo = _repo_with_preserved_tree(tmp_path, "agent-klabauter", _AGENT_KLABAUTER_PREFIX)
    long_rel = _AGENT_KLABAUTER_PREFIX + "/".join(["preserved-deep-directory-segment"] * 7) + ".txt"
    assert len(long_rel) > 200
    _stage_by_name(repo, long_rel, "snapshot\n")
    _git(repo, "commit", "-q", "-m", "deep snapshot path")

    ok, msg = check_tier_a_zero_tolerance(repo)

    assert ok is False, msg
    assert long_rel in msg


def test_prefix_exclusion_is_repo_scoped(tmp_path: Path) -> None:
    """Same repo-scoping contract as EXEMPTIONS: `state/review-trail/` and
    `state/` paths generally exist in more than one fleet repo, so a grant to
    one must never silently cover a sibling's genuinely-live file."""
    sibling = _repo_with_preserved_tree(tmp_path, "some-unrelated-sibling", _AGENT_KLABAUTER_PREFIX)
    inside = f"{_AGENT_KLABAUTER_PREFIX}nested/check-thing.py"

    result = scan(sibling)

    assert inside in result["env_shebang"]
    assert inside in result["posix_path_assumption"]


def test_migrated_m8_snapshot_entries_are_still_excluded_after_migration(tmp_path: Path) -> None:
    """Migration proof: the three hand-listed DoE m8-baseline `path_separator`
    entries were deleted from EXEMPTIONS in favour of one prefix. The class
    they named must still be invisible -- migrating a carve-out must not
    quietly re-expose what it covered."""
    repo = _repo_with_preserved_tree(tmp_path, "coordinator-content-repo", _DOE_PREFIX)
    for name in (
        "block_subagent_commit.py",
        "block_subagent_destructive_action.py",
        "dispatch_checks.py",
    ):
        (repo / _DOE_PREFIX / name).write_text(_MULTI_CLASS_VIOLATOR, encoding="utf-8")
    _commit_all(repo, "m8 snapshot")

    result = scan(repo)

    assert repo_key_for_root(repo) == REPO_CONTENT_ROOT
    for name in (
        "block_subagent_commit.py",
        "block_subagent_destructive_action.py",
        "dispatch_checks.py",
    ):
        assert f"{_DOE_PREFIX}{name}" not in result["path_separator"]


_MIRRORED_BIN_PREFIX = "coordinator/bin/"
_MODE_BITS_VIOLATOR = (
    "import os\n"
    "def probe(p):\n"
    "    return os.access(p, os.X_OK)\n"
)


def _repo_with_mirrored_bin(tmp_path: Path, dir_name: str) -> Path:
    repo = tmp_path / dir_name
    for rel in ("coordinator/bin/lib/mirrored.py", "coordinator/lib/live.py"):
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(_MODE_BITS_VIOLATOR, encoding="utf-8")
    _git(repo, "init", "-q")
    _seed_identity(repo, dir_name)
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _commit_all(repo)
    return repo


def test_doe_scan_skips_the_mirrored_agent_klabauter_bin_but_still_sees_its_own_code(tmp_path: Path) -> None:
    repo = _repo_with_mirrored_bin(tmp_path, "coordinator-content-repo")

    result = scan(repo)

    assert repo_key_for_root(repo) == REPO_CONTENT_ROOT
    assert is_prefix_excluded("coordinator/bin/lib/mirrored.py", REPO_CONTENT_ROOT)
    assert "coordinator/bin/lib/mirrored.py" not in result["posix_mode_bits"]
    assert "coordinator/lib/live.py" in result["posix_mode_bits"]


def test_agent_klabauter_scan_still_covers_coordinator_bin(tmp_path: Path) -> None:
    repo = _repo_with_mirrored_bin(tmp_path, "agent-klabauter")

    result = scan(repo)

    assert repo_key_for_root(repo) == REPO_PROJECT_MAKIMA
    assert _MIRRORED_BIN_PREFIX not in EXEMPT_PREFIXES[REPO_PROJECT_MAKIMA]
    assert not is_prefix_excluded("coordinator/bin/lib/mirrored.py", REPO_PROJECT_MAKIMA)
    assert "coordinator/bin/lib/mirrored.py" in result["posix_mode_bits"]


def test_real_tree_mirrored_bin_files_are_judged_on_agent_klabauter_side(real_tree_scans) -> None:
    """python_interp.py and unimatrix-install.py both trip posix_mode_bits in
    agent-klabauter's own scan; each is covered by a live EXEMPTIONS grant, so neither
    surfaces in the post-exemption result."""
    result, raw = real_tree_scans
    for relpath in (
        "coordinator/bin/lib/python_interp.py",
        "coordinator/bin/unimatrix-install.py",
    ):
        assert relpath in EXEMPTIONS["posix_mode_bits"][REPO_PROJECT_MAKIMA]
        assert relpath in raw["posix_mode_bits"]
        assert relpath not in result["posix_mode_bits"]


def test_stale_exempt_prefix_is_red(tmp_path: Path) -> None:
    """Same discipline as `test_no_parity_exemption_is_stale`: a prefix
    matching no tracked file excuses nothing and would silently cover whatever
    lands at that path next -- strictly worse for a directory-wide grant than
    for a one-file one, since the successor content need not resemble what the
    grant was written about at all. Fixture is a repo that derives the
    agent_klabauter key but has no preserved tree."""
    repo = tmp_path / "agent-klabauter"
    (repo / "coordinator").mkdir(parents=True)
    (repo / "coordinator" / "live.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "init", "-q")
    _seed_identity(repo, "agent-klabauter")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _commit_all(repo)

    ok, msg = check_no_stale_exempt_prefixes(repo)

    assert ok is False, msg
    assert _AGENT_KLABAUTER_PREFIX in msg
    assert "shrink-only" in msg


def test_stale_prefix_check_is_green_when_the_preserved_tree_exists(tmp_path: Path) -> None:
    """Positive control for the staleness gate: it must not fire merely
    because prefixes are declared. `check_no_stale_exempt_prefixes` checks
    EVERY prefix registered under the scanned repo's key, not just the one
    this fixture was originally built around -- so a repo claiming to BE
    agent-klabauter must carry a matching tracked file under every
    agent_klabauter-keyed EXEMPT_PREFIXES entry, not only `_AGENT_KLABAUTER_PREFIX`,
    or this positive control would false-fire the moment a second grant
    (e.g. the frozen-fixture-bytes prefixes) is added."""
    repo = _repo_with_preserved_tree(tmp_path, "agent-klabauter", _AGENT_KLABAUTER_PREFIX)
    for prefix in EXEMPT_PREFIXES.get(REPO_PROJECT_MAKIMA, {}):
        if prefix == _AGENT_KLABAUTER_PREFIX:
            continue
        target = repo / prefix / "specimen.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(_MULTI_CLASS_VIOLATOR, encoding="utf-8")
    _commit_all(repo, "seed remaining agent_klabauter prefixes")

    ok, msg = check_no_stale_exempt_prefixes(repo)

    assert ok is True, msg


def test_every_exempt_prefix_is_directory_scoped_and_repo_relative() -> None:
    """Shape bar. A prefix without a trailing `/` swallows sibling paths that
    merely share a name stem; a backslash or leading-slash spelling can never
    match a `git ls-files` relpath and is silently inert."""
    for repo_key, prefixes in EXEMPT_PREFIXES.items():
        for prefix in prefixes:
            assert prefix.endswith("/"), f"{repo_key}: {prefix!r} must end in '/'"
            assert not prefix.startswith("/"), f"{repo_key}: {prefix!r} must be repo-relative"
            assert "\\" not in prefix, f"{repo_key}: {prefix!r} must be forward-slash spelled"
            assert ".." not in prefix, f"{repo_key}: {prefix!r} must not escape the repo"


def test_every_exempt_prefix_carries_a_written_reason() -> None:
    """A directory-scope exclusion is a bigger hammer than a per-file one, so
    the rationale bar is higher than EXEMPTIONS' -- it has to state which
    admission test the tree passes, not merely assert it does."""
    for repo_key, prefixes in EXEMPT_PREFIXES.items():
        for prefix, reason in prefixes.items():
            assert isinstance(reason, str) and len(reason.split()) >= 25, (
                f"EXEMPT_PREFIXES[{repo_key!r}][{prefix!r}] needs a real "
                f"reason, got {reason!r}"
            )


def test_every_exempt_prefix_repo_key_is_a_canonical_fleet_repo_key() -> None:
    """Same inert-key trap EXEMPTIONS' own key test closes: a key that is not
    the normalized form of a clone directory name can never match a scanned
    root, so the grant would silently never apply."""
    for repo_key in EXEMPT_PREFIXES:
        assert repo_key == _normalize_repo_key(repo_key), (
            f"EXEMPT_PREFIXES key {repo_key!r} is not a normalized fleet repo "
            "key and can never match a scanned root"
        )


def test_real_tree_mirror_native_files_are_prefix_excluded(real_tree_scans) -> None:
    """Real-tree wiring for the case that motivated this mechanism: the
    klabauter CI harness homed under dist/mirror-native/ by 720d56204, whose 8
    `#!/usr/bin/env python3` scripts (also 100755, deliberately — the mirror's
    own check-exec-bit.py gate requires it) landed as new env_shebang and
    mode_100755 violations. Asserted against `git ls-files` (the index), not
    the working tree, so the result does not depend on which files a
    concurrent session happens to have checked out on disk."""
    tracked = subprocess.run(
        ["git", "-C", str(_REPO_ROOT), "ls-files", _AGENT_KLABAUTER_PREFIX],
        capture_output=True,
        text=True,
        check=True,
        creationflags=_NO_WINDOW,
    ).stdout.split()
    assert tracked, f"{_AGENT_KLABAUTER_PREFIX} has no tracked files -- prefix is stale"

    shebanged = [
        f
        for f in tracked
        if subprocess.run(
            ["git", "-C", str(_REPO_ROOT), "show", f":{f}"],
            capture_output=True,
            text=True,
            check=True,
            creationflags=_NO_WINDOW,
        ).stdout.startswith("#!/usr/bin/env")
    ]
    assert len(shebanged) == 8, (
        f"expected the 8 preserved klabauter CI scripts, got {shebanged}"
    )

    result, _raw = real_tree_scans
    for relpath in tracked:
        assert is_prefix_excluded(relpath, REPO_PROJECT_MAKIMA)
        for cls in PREFIX_EXCLUDABLE_CLASSES:
            assert relpath not in result[cls]


def test_no_per_file_exemption_is_subsumed_by_a_prefix() -> None:
    """The two mechanisms must not silently overlap. A hand-listed EXEMPTIONS
    relpath sitting under one of its own repo's prefixes is already invisible,
    so its written reason is never read and never re-examined -- the residue
    that migrating the m8-baseline entries removed, and that would grow back
    one entry at a time without this."""
    for cls, per_repo in EXEMPTIONS.items():
        for repo_key, relpaths in per_repo.items():
            for relpath in relpaths:
                assert not (
                    cls in PREFIX_EXCLUDABLE_CLASSES
                    and is_prefix_excluded(relpath, repo_key)
                ), (
                    f"EXEMPTIONS[{cls!r}][{repo_key!r}][{relpath!r}] is already "
                    "covered by an EXEMPT_PREFIXES entry -- delete the "
                    "redundant per-file grant so one mechanism owns this path"
                )


# ---------------------------------------------------------------------------
# FILE-based prefix exclusion (`state/posix-exec-exempt-prefixes.json`,
# 2026-08-03, example-retrieval-repo thread): the same EXEMPT_PREFIXES admission test,
# granted per-repo from a file instead of an in-code dict this module's own
# maintainer must edit.
# ---------------------------------------------------------------------------

_FILE_PREFIX_REASON = (
    "Verbatim third-party vendor tree, byte-identical to its upstream "
    "publisher and never imported, executed, or installed by this repo -- "
    "satisfies the same admission test as EXEMPT_PREFIXES, granted here via "
    "the file mechanism instead of an in-code entry."
)


def _write_file_exempt_prefixes(repo: Path, entries: dict) -> None:
    prefixes_path = repo / "state" / "posix-exec-exempt-prefixes.json"
    prefixes_path.parent.mkdir(parents=True, exist_ok=True)
    prefixes_path.write_text(json.dumps(entries), encoding="utf-8")


def test_file_exempt_prefix_hides_matching_tracked_file_from_scan(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    victim = repo / "vendor/thing/tool.py"
    victim.parent.mkdir(parents=True)
    victim.write_text("#!/usr/bin/env python3\nopen('x').read()\n", encoding="utf-8")
    _write_file_exempt_prefixes(repo, {"vendor/thing/": _FILE_PREFIX_REASON})
    _commit_all(repo)

    result = scan(repo)

    assert "vendor/thing/tool.py" not in result["env_shebang"]
    assert "vendor/thing/tool.py" not in result["implicit_encoding"]


def test_file_exempt_prefix_absent_leaves_scan_unaffected(tmp_path: Path) -> None:
    """Positive control: no declared file means no additional exclusions --
    the common case, since most repos declare none."""
    repo = _init_repo(tmp_path)
    victim = repo / "vendor/thing/tool.py"
    victim.parent.mkdir(parents=True)
    victim.write_text("#!/usr/bin/env python3\nopen('x').read()\n", encoding="utf-8")
    _commit_all(repo)

    result = scan(repo)

    assert "vendor/thing/tool.py" in result["env_shebang"]


def test_file_exempt_prefix_malformed_json_degrades_to_no_exclusions(tmp_path: Path) -> None:
    """Negative-spec: corrupt JSON must never crash the scan, and must never
    silently exclude anything -- a broken declaration widens visible debt,
    it does not swallow it."""
    repo = _init_repo(tmp_path)
    victim = repo / "vendor/thing/tool.py"
    victim.parent.mkdir(parents=True)
    victim.write_text("#!/usr/bin/env python3\nopen('x').read()\n", encoding="utf-8")
    prefixes_path = repo / "state" / "posix-exec-exempt-prefixes.json"
    prefixes_path.parent.mkdir(parents=True, exist_ok=True)
    prefixes_path.write_text("{not valid json", encoding="utf-8")
    _commit_all(repo)

    result = scan(repo)

    assert "vendor/thing/tool.py" in result["env_shebang"]


def test_file_exempt_prefix_missing_trailing_slash_is_ignored(tmp_path: Path) -> None:
    """Same shape bar as EXEMPT_PREFIXES: a prefix without a trailing `/`
    would swallow a similarly-named sibling, so a malformed entry is dropped
    rather than honored."""
    repo = _init_repo(tmp_path)
    victim = repo / "vendor/thing/tool.py"
    victim.parent.mkdir(parents=True)
    victim.write_text("#!/usr/bin/env python3\nopen('x').read()\n", encoding="utf-8")
    _write_file_exempt_prefixes(repo, {"vendor/thing": _FILE_PREFIX_REASON})
    _commit_all(repo)

    result = scan(repo)

    assert "vendor/thing/tool.py" in result["env_shebang"]


def test_file_exempt_prefix_empty_reason_is_ignored(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    victim = repo / "vendor/thing/tool.py"
    victim.parent.mkdir(parents=True)
    victim.write_text("#!/usr/bin/env python3\nopen('x').read()\n", encoding="utf-8")
    _write_file_exempt_prefixes(repo, {"vendor/thing/": "   "})
    _commit_all(repo)

    result = scan(repo)

    assert "vendor/thing/tool.py" in result["env_shebang"]


def test_file_exempt_prefix_never_suppresses_tier_a(tmp_path: Path) -> None:
    """Same scope limit as the in-code mechanism: Tier A is a fact about the
    whole repo's checkout, never suppressed by a prefix of either kind."""
    repo = _init_repo(tmp_path)
    long_rel = "vendor/thing/" + "/".join(["segment"] * 40) + ".txt"
    assert len(long_rel) > 200
    _write_file_exempt_prefixes(repo, {"vendor/thing/": _FILE_PREFIX_REASON})
    _git(repo, "add", "state")
    _stage_by_name(repo, long_rel, "x\n")
    _git(repo, "commit", "-q", "-m", "seed")

    ok, msg = check_tier_a_zero_tolerance(repo)

    assert ok is False, msg
    assert long_rel in msg


def test_file_exempt_prefix_is_scoped_to_its_own_root(tmp_path: Path) -> None:
    """The file lives inside the repo it exempts -- scanning a DIFFERENT
    root must never pick up another repo's declared file."""
    (tmp_path / "repo-a").mkdir()
    (tmp_path / "repo-b").mkdir()
    repo_a = _init_repo(tmp_path / "repo-a")
    _write_file_exempt_prefixes(repo_a, {"vendor/thing/": _FILE_PREFIX_REASON})
    (repo_a / "vendor" / "thing").mkdir(parents=True, exist_ok=True)
    (repo_a / "vendor" / "thing" / "tool.py").write_text(
        "#!/usr/bin/env python3\nopen('x').read()\n", encoding="utf-8"
    )
    _commit_all(repo_a)

    repo_b = _init_repo(tmp_path / "repo-b")
    (repo_b / "vendor" / "thing").mkdir(parents=True, exist_ok=True)
    (repo_b / "vendor" / "thing" / "tool.py").write_text(
        "#!/usr/bin/env python3\nopen('x').read()\n", encoding="utf-8"
    )
    _commit_all(repo_b)

    result_b = scan(repo_b)

    assert "vendor/thing/tool.py" in result_b["env_shebang"]


def test_is_prefix_excluded_backward_compatible_without_root() -> None:
    """Every pre-existing call site (this suite's own EXEMPT_PREFIXES tests
    among them) calls `is_prefix_excluded(relpath, repo_key)` with no `root`
    -- that must keep answering from the in-code EXEMPT_PREFIXES alone."""
    assert is_prefix_excluded("dist/mirror-native/thing.py", REPO_PROJECT_MAKIMA)


def test_check_no_stale_exempt_prefixes_flags_stale_file_based_prefix(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "coordinator").mkdir()
    (repo / "coordinator" / "live.py").write_text("x = 1\n", encoding="utf-8")
    _write_file_exempt_prefixes(repo, {"vendor/gone/": _FILE_PREFIX_REASON})
    _commit_all(repo)

    ok, msg = check_no_stale_exempt_prefixes(repo)

    assert ok is False, msg
    assert "vendor/gone/" in msg


# ---------------------------------------------------------------------------
# --json CLI mode (2026-08-03, example-retrieval-repo thread): machine-readable output
# for CI tooling that would otherwise have to text-scrape stdout.
# ---------------------------------------------------------------------------

def test_main_json_flag_emits_valid_json_with_expected_top_level_keys(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _init_repo(tmp_path)
    (repo / "clean.py").write_text("x = 1\n", encoding="utf-8")
    _commit_all(repo)
    baseline_path = repo / "state" / "posix-exec-baseline.json"
    baseline_path.parent.mkdir(parents=True, exist_ok=True)
    baseline_path.write_text(json.dumps({cls: [] for cls in CLASSES}), encoding="utf-8")

    exit_code = main(["--root", str(repo), "--baseline", str(baseline_path), "--json"])
    out = capsys.readouterr().out

    payload = json.loads(out)
    assert exit_code == 0
    assert payload["ok"] is True
    assert set(payload["checks"]) == {
        "baseline",
        "baseline_growth",
        "tier_a",
        "implicit_encoding",
        "stale_exempt_prefixes",
        "stale_baseline_entries",
        "stale_fixture_markers",
        "stale_exemptions",
    }
    assert "scan" in payload
    assert "env_shebang" in payload["scan"]


def test_main_json_flag_reports_new_violation_as_not_ok(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _init_repo(tmp_path)
    (repo / "tool.sh").write_text("#!/usr/bin/env bash\necho hi\n", encoding="utf-8")
    _commit_all(repo)
    baseline_path = repo / "state" / "posix-exec-baseline.json"
    baseline_path.parent.mkdir(parents=True, exist_ok=True)
    baseline_path.write_text(json.dumps({cls: [] for cls in CLASSES}), encoding="utf-8")

    exit_code = main(["--root", str(repo), "--baseline", str(baseline_path), "--json"])
    out = capsys.readouterr().out

    payload = json.loads(out)
    assert exit_code == 1
    assert payload["ok"] is False
    assert payload["checks"]["baseline"]["ok"] is False
    assert "tool.sh" in payload["scan"]["env_shebang"]


def test_main_without_json_flag_prints_human_readable_text_not_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _init_repo(tmp_path)
    (repo / "clean.py").write_text("x = 1\n", encoding="utf-8")
    _commit_all(repo)
    baseline_path = repo / "state" / "posix-exec-baseline.json"
    baseline_path.parent.mkdir(parents=True, exist_ok=True)
    baseline_path.write_text(json.dumps({cls: [] for cls in CLASSES}), encoding="utf-8")

    exit_code = main(["--root", str(repo), "--baseline", str(baseline_path)])
    out = capsys.readouterr().out

    assert exit_code == 0
    assert "OK" in out
    with pytest.raises(json.JSONDecodeError):
        json.loads(out)


def test_main_flags_stale_exemption_through_the_wired_check(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """AC13's wiring proof at the main() boundary, not just the direct
    function call: `test_check_no_stale_exemptions_flags_a_grant_whose_
    file_no_longer_offends` above proves the function's own logic, but
    that is exactly what let the wiring gap (Review: coordinator:code-
    reviewer, 2026-08-14, wfc-S1 finding 1) go unnoticed -- a passing
    unit test on the bare function says nothing about whether the gate
    binary (main()) ever calls it. This drives main() itself and asserts
    the stale grant fails the run through --json's stale_exemptions key
    AND the process exit code, so a future regression that re-drops the
    wiring (but leaves the function and its own unit tests intact) fails
    red here."""
    repo = _init_repo(tmp_path)
    (repo / "coordinator").mkdir()
    fixed = repo / "coordinator" / "fixed-tool.py"
    fixed.write_text("print('hello')\n", encoding="utf-8")
    _commit_all(repo)
    baseline_path = repo / "state" / "posix-exec-baseline.json"
    baseline_path.parent.mkdir(parents=True, exist_ok=True)
    baseline_path.write_text(json.dumps({cls: [] for cls in CLASSES}), encoding="utf-8")

    repo_key = repo_key_for_root(repo)
    orig = check_posix_exec_assumptions.EXEMPTIONS
    check_posix_exec_assumptions.EXEMPTIONS = {
        "env_shebang": {repo_key: {"coordinator/fixed-tool.py": "stale grant"}},
    }
    try:
        exit_code = main(["--root", str(repo), "--baseline", str(baseline_path), "--json"])
    finally:
        check_posix_exec_assumptions.EXEMPTIONS = orig
    out = capsys.readouterr().out

    payload = json.loads(out)
    assert exit_code == 1
    assert payload["ok"] is False
    assert payload["checks"]["stale_exemptions"]["ok"] is False
    assert "coordinator/fixed-tool.py" in payload["checks"]["stale_exemptions"]["message"]


def test_real_tree_has_no_stale_exempt_prefix() -> None:
    ok, msg = check_no_stale_exempt_prefixes(_REPO_ROOT)
    assert ok, msg


def test_real_tree_passes_tier_a_zero_tolerance(real_tree_scans) -> None:
    ok, msg = check_tier_a_zero_tolerance(_REPO_ROOT, precomputed=real_tree_scans[0])
    assert ok, msg


def test_real_tree_passes_implicit_encoding_zero_tolerance(real_tree_scans) -> None:
    ok, msg = check_implicit_encoding_zero_tolerance(
        _REPO_ROOT, precomputed=real_tree_scans[0]
    )
    assert ok, msg


# ---------------------------------------------------------------------------
# Debt-line desync: current scan vs frozen baseline must be printed as two
# distinct, unmistakable numbers -- never one bare count a reader could
# conflate with the baseline file's own total.
# ---------------------------------------------------------------------------

def test_debt_line_states_current_and_baseline_totals_distinctly_on_desync(tmp_path: Path) -> None:
    """Crafted baseline (2 entries, one of them stale) vs crafted scan (1
    live violation, 1 NEW) driven through `check_against_baseline` -- the
    same code path `main()` uses. The debt line must name BOTH totals
    explicitly and not collapse them into a single ambiguous number."""
    repo = _init_repo(tmp_path)
    (repo / "new.sh").write_text("#!/usr/bin/env bash\n")
    _commit_all(repo)

    baseline_dir = repo / "state"
    baseline_dir.mkdir()
    baseline_path = baseline_dir / "posix-exec-baseline.json"
    baseline_path.write_text(
        json.dumps(
            {
                cls: (["gone.sh", "also-gone.sh"] if cls == "env_shebang" else [])
                for cls in CLASSES
            }
        )
    )

    ok, msg = check_against_baseline(repo, baseline_path)

    assert ok is False
    assert "current scan 1 violation(s)" in msg
    assert "frozen baseline 2 entry(ies)" in msg
    # The bare pre-fix phrasing must be gone -- a reader must not be able to
    # mistake the current-scan number for the baseline's own count.
    assert "pre-existing violation(s)" not in msg
    assert "baseline-frozen; shrinks" not in msg
    assert "1 NEW violation(s) not yet in the baseline" in msg
    assert "stale baseline entry(ies)" in msg


def test_debt_line_omits_desync_explanation_when_totals_match(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "tool.sh").write_text("#!/usr/bin/env bash\n")
    _commit_all(repo)

    baseline_dir = repo / "state"
    baseline_dir.mkdir()
    baseline_path = baseline_dir / "posix-exec-baseline.json"
    baseline_path.write_text(
        json.dumps({cls: (["tool.sh"] if cls == "env_shebang" else []) for cls in CLASSES})
    )

    ok, msg = check_against_baseline(repo, baseline_path)

    assert ok is True
    assert "current scan 1 violation(s)" in msg
    assert "frozen baseline 1 entry(ies)" in msg
    assert "Difference explained by" not in msg


# ---------------------------------------------------------------------------
# check_no_stale_baseline_entries: stale grandfather slots.
# ---------------------------------------------------------------------------

def test_check_no_stale_baseline_entries_is_green_when_baseline_is_subset_of_scan(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "tool.sh").write_text("#!/usr/bin/env bash\n")
    _commit_all(repo)

    baseline_dir = repo / "state"
    baseline_dir.mkdir()
    baseline_path = baseline_dir / "posix-exec-baseline.json"
    baseline_path.write_text(
        json.dumps({cls: (["tool.sh"] if cls == "env_shebang" else []) for cls in CLASSES})
    )

    ok, msg = check_no_stale_baseline_entries(repo, baseline_path)

    assert ok is True, msg
    assert "OK" in msg


def test_check_no_stale_baseline_entries_reds_on_path_absent_from_scan(tmp_path: Path) -> None:
    """A baseline entry naming a path the current scan does not produce for
    that class -- deleted, renamed, or fixed -- is a dead grandfather slot
    that must be surfaced RED, named, and attributed to its class."""
    repo = _init_repo(tmp_path)
    (repo / "clean.py").write_text("x = 1\n", encoding="utf-8")
    _commit_all(repo)

    baseline_dir = repo / "state"
    baseline_dir.mkdir()
    baseline_path = baseline_dir / "posix-exec-baseline.json"
    baseline_path.write_text(
        json.dumps(
            {cls: (["deleted-tool.sh"] if cls == "env_shebang" else []) for cls in CLASSES}
        )
    )

    ok, msg = check_no_stale_baseline_entries(repo, baseline_path)

    assert ok is False, msg
    assert "STALE BASELINE ENTRIES" in msg
    assert "env_shebang" in msg
    assert "deleted-tool.sh" in msg
    assert "shrink-only" in msg


def test_check_no_stale_baseline_entries_isolates_per_class(tmp_path: Path) -> None:
    """A stale entry in one class must not be misattributed to another, and
    a class with no stale entries must not appear in the stale listing."""
    repo = _init_repo(tmp_path)
    (repo / "tool.sh").write_text("#!/usr/bin/env bash\n")
    _commit_all(repo)

    baseline_dir = repo / "state"
    baseline_dir.mkdir()
    baseline_path = baseline_dir / "posix-exec-baseline.json"
    baseline = {cls: [] for cls in CLASSES}
    baseline["env_shebang"] = ["tool.sh"]  # still live -- not stale
    baseline["mode_100755"] = ["nonexistent-mode-entry.sh"]  # stale
    baseline_path.write_text(json.dumps(baseline))

    ok, msg = check_no_stale_baseline_entries(repo, baseline_path)

    assert ok is False, msg
    assert "mode_100755" in msg
    assert "nonexistent-mode-entry.sh" in msg
    # env_shebang's still-live entry must not be listed as stale.
    env_shebang_idx = msg.find("env_shebang:")
    assert env_shebang_idx == -1 or "stale entry" not in msg[env_shebang_idx:env_shebang_idx + 40]


def test_check_no_stale_baseline_entries_reads_committed_state_not_working_tree(tmp_path: Path) -> None:
    """`state/posix-exec-baseline.json` records COMMITTED reality, not this
    session's uncommitted edits. A path present (and genuinely violating) at
    HEAD but deleted only from the working tree -- e.g. a peer's uncommitted
    edit on a tree carrying ~50 concurrent sessions -- must NOT read as
    stale: `scan()` itself stays working-tree-scoped (every other caller's
    behavior is unchanged), but this check must re-verify a "missing"
    candidate against HEAD before declaring it a dead grandfather slot. See
    docs/plans/2026-08-14-clear-the-windows-first-class-residuals.md R3."""
    repo = _init_repo(tmp_path)
    victim = repo / "tool.sh"
    victim.write_text("#!/usr/bin/env bash\necho hi\n")
    _commit_all(repo)

    baseline_dir = repo / "state"
    baseline_dir.mkdir()
    baseline_path = baseline_dir / "posix-exec-baseline.json"
    baseline_path.write_text(
        json.dumps({cls: (["tool.sh"] if cls == "env_shebang" else []) for cls in CLASSES})
    )

    # Working-tree-only deletion -- committed at HEAD, gone on disk, never
    # staged. `_tracked_files()` (git ls-files, index-based) still lists it;
    # only `open(abspath)` inside `scan()` fails.
    victim.unlink()

    ok, msg = check_no_stale_baseline_entries(repo, baseline_path)

    assert ok is True, msg
    assert "tool.sh" not in msg


def test_check_no_stale_baseline_entries_still_reds_when_genuinely_gone_at_head(tmp_path: Path) -> None:
    """The committed-state re-check must not blanket-suppress every
    "missing from scan" candidate -- a path that is ALSO gone (or no longer
    violating) at HEAD stays a genuine dead grandfather slot."""
    repo = _init_repo(tmp_path)
    victim = repo / "tool.sh"
    victim.write_text("#!/usr/bin/env bash\necho hi\n")
    _commit_all(repo)

    baseline_dir = repo / "state"
    baseline_dir.mkdir()
    baseline_path = baseline_dir / "posix-exec-baseline.json"
    baseline_path.write_text(
        json.dumps({cls: (["tool.sh"] if cls == "env_shebang" else []) for cls in CLASSES})
    )

    victim.unlink()
    _commit_all(repo, message="delete tool.sh")

    ok, msg = check_no_stale_baseline_entries(repo, baseline_path)

    assert ok is False, msg
    assert "tool.sh" in msg


# ---------------------------------------------------------------------------
# AC7 (C6, docs/plans/2026-08-14-windows-first-class-gate-and-exemptions.md):
# no EXEMPTIONS entry may exist without naming an admission test -- what
# converts the PM's "a well-reasoned exemption that survives adversarial
# review stands" from a remembered norm into an artifact -- plus the two
# eng-director extensions from his own overturned-grant review
# (state/review-trail/findings/2026-08-14-c4c1-resolve-python-grant-strike-
# adversarial-review.md): every admission-test edit bound to a resolvable
# decision record, and every third-test grant carrying its four evidence
# items plus the elimination-target clause.
# ---------------------------------------------------------------------------

_ADMISSION_TEST_MARKERS = (
    "two-leg pair",
    "two-leg-pair",
    "admission test:",
    "permanent artifact-shape irreducibility",
)


def test_every_exemption_names_an_admission_test() -> None:
    """AC7: no EXEMPTIONS entry can exist without its reason text naming
    which of the three admission tests (module docstring) it invokes --
    not a description of what the file does. This is the mechanism the C6
    chunk body asks for; without it, a future grant can be written the
    same free-prose way the struck resolve-python.sh grant was."""
    for cls, per_repo in EXEMPTIONS.items():
        for repo_key, relpaths in per_repo.items():
            for relpath, reason in relpaths.items():
                lowered = reason.lower()
                assert any(marker in lowered for marker in _ADMISSION_TEST_MARKERS), (
                    f"EXEMPTIONS[{cls!r}][{repo_key!r}][{relpath!r}] reason "
                    "text does not name which admission test it invokes "
                    "(expected one of the two-leg-pair test, the "
                    "path_separator/posix_mode_bits two-way discriminator "
                    "['Admission test:' prefix], or the third "
                    "permanent-artifact-shape-irreducibility test) -- a "
                    f"description of what the file does is not sufficient. "
                    f"Reason: {reason!r}"
                )


_DECISION_RECORD_CITATION = re.compile(
    r"state/(?:audits|review-trail)/[\w./-]+\.(?:md|yaml)"
)


def test_every_admission_test_edit_cites_a_resolvable_decision_record() -> None:
    """Eng-director extension (2026-08-14, his own review of the overturned
    C4c1 grant): the module docstring cites the third admission test's
    ruling by relpath, but nothing previously checked that relpath
    resolves -- so a future grant (or a fourth admission test) could cite
    a decision record that does not exist and nothing would fail. Every
    state/audits/... or state/review-trail/... citation in the module's own
    docstring, where the admission tests themselves are defined, must
    resolve to a real file in this repo.

    Hyphen-wrapped filenames (this docstring word-wraps at 79 columns and a
    citation can wrap mid-hyphen) are re-joined before matching -- a naive
    single-line regex would silently see only the un-wrapped citations and
    never notice a wrapped one going stale."""
    doc = check_posix_exec_assumptions.__doc__
    collapsed = re.sub(r"-\n\s*", "-", doc)
    collapsed = " ".join(collapsed.split())
    cited = sorted(set(_DECISION_RECORD_CITATION.findall(collapsed)))
    assert cited, (
        "expected at least one state/audits/... or state/review-trail/... "
        "decision-record citation in the module docstring -- the third "
        "admission test's ruling should be discoverable there"
    )
    missing = [p for p in cited if not (_REPO_ROOT / p).is_file()]
    assert not missing, (
        "module docstring cites decision record(s) that do not resolve on "
        f"disk: {missing} -- an admission-test edit must cite a record "
        "that actually exists, never a promise of one"
    )


_THIRD_TEST_EVIDENCE_ITEMS = (
    "the mechanism, stated concretely",
    "permanence, not contingency",
    "the windows leg, named",
    "a live caller, named",
)


def test_module_docstring_third_admission_test_states_all_four_evidence_items() -> None:
    """Eng-director extension: a third-test grant carries its four evidence
    items plus the elimination-target clause, or no grant -- same
    discipline as every other EXEMPTIONS bar in this module. The
    2026-08-13 grant failed item 3 of this four-item bar the same document
    authored, and nothing caught it. This pins the bar ITSELF (the module
    docstring's own four-item list) so a future edit cannot quietly drop an
    item without a test noticing -- a per-grant checker cannot exist today
    because no third-test grant currently survives in EXEMPTIONS (the one
    example, resolve-python.sh, was struck 2026-08-14); this is the
    equivalent guard on the bar definition itself, ready to extend to a
    per-entry check the day a new third-test grant is added."""
    doc = " ".join(check_posix_exec_assumptions.__doc__.split()).lower()
    for item in _THIRD_TEST_EVIDENCE_ITEMS:
        assert item in doc, (
            f"module docstring no longer states third-admission-test "
            f"evidence item {item!r} -- the four-item bar (mechanism, "
            "permanence, Windows leg, live caller) plus the "
            "elimination-target clause must all remain discoverable in "
            "the docstring that defines the third admission test"
        )
    assert "elimination-target clause" in doc, (
        "module docstring no longer states the elimination-target clause "
        "required alongside the third admission test's four evidence items"
    )


def test_no_third_test_exemption_entry_lacks_all_four_evidence_markers() -> None:
    """Per-entry backstop: any EXEMPTIONS entry that invokes the third
    admission test (names 'permanent artifact-shape irreducibility' or is
    filed as an 'IRREDUCIBILITY_REASON') must itself carry markers for all
    four evidence items, not merely cite the test by name. Currently
    vacuous-but-armed (no third-test entry survives in EXEMPTIONS as of
    this drain -- resolve-python.sh's grant was struck 2026-08-14) --
    intentionally still asserted so the day a new third-test grant lands,
    this fires immediately if it is evidence-incomplete, exactly the gap
    that let the 2026-08-13 grant through with item 3 missing."""
    markers = ("mechanism:", "permanence:", "windows leg:", "live caller:")
    for cls, per_repo in EXEMPTIONS.items():
        for repo_key, relpaths in per_repo.items():
            for relpath, reason in relpaths.items():
                lowered = reason.lower()
                if "permanent artifact-shape irreducibility" not in lowered:
                    continue
                missing = [m for m in markers if m not in lowered]
                assert not missing, (
                    f"EXEMPTIONS[{cls!r}][{repo_key!r}][{relpath!r}] invokes "
                    f"the third admission test but is missing evidence "
                    f"item(s) {missing} -- all four (mechanism, permanence, "
                    "Windows leg, live caller) are required, or no grant"
                )

    # the loop above provides zero live coverage while no real EXEMPTIONS
    # entry invokes the third admission test (true as of this drain), and
    # the prior `assert checked_any_third_test_entry in (True, False)`
    # tautology could never fail regardless. These fixtures exercise the
    # exact same per-entry logic against a synthetic entry, so the check
    # itself is proven capable of failing, independent of whether a real
    # third-test grant currently exists.
    complete_reason = (
        "permanent artifact-shape irreducibility -- mechanism: resolves "
        "PYTHON_BIN before any Python exists to run. permanence: not "
        "contingent on any peer artifact's shape. windows leg: "
        "<settings-home>/bin/tool.cmd. live caller: install-substrate.py."
    )
    incomplete_reason = (
        "permanent artifact-shape irreducibility -- mechanism: resolves "
        "PYTHON_BIN before any Python exists to run. permanence: not "
        "contingent on any peer artifact's shape."
    )

    def _missing_markers(reason: str) -> list[str]:
        lowered = reason.lower()
        return [m for m in markers if m not in lowered]

    assert not _missing_markers(complete_reason)
    assert _missing_markers(incomplete_reason) == ["windows leg:", "live caller:"]


# ---------------------------------------------------------------------------
# AC13 (highest-value artifact in the plan): every surviving EXEMPTIONS
# entry's file must still produce a hit for its class under a real-tree
# scan with EXEMPTIONS disabled -- the staleness direction
# test_real_tree_every_agent_klabauter_exemption_is_actually_subtracted does not
# cover (that test only proves an exempted file stays invisible, which is
# exactly what a STALE grant also produces). Mirrors
# check_no_stale_exempt_prefixes' discipline one mechanism down (per-file
# instead of per-directory) and test_no_parity_exemption_is_stale's
# "empty the exemption set and see if it's still an offender" mechanism in
# coordinator_core/test_bin_launcher_parity.py.
# ---------------------------------------------------------------------------

def test_check_no_stale_exemptions_passes_with_no_exemptions_declared(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "clean.py").write_text("x = 1\n", encoding="utf-8")
    _commit_all(repo)

    ok, msg = check_no_stale_exemptions(repo)

    assert ok is True, msg
    assert "no EXEMPTIONS entries declared" in msg


def test_check_no_stale_exemptions_flags_a_grant_whose_file_no_longer_offends(tmp_path: Path) -> None:
    """Synthetic repro of exactly what AC13 caught on the real tree: a
    tracked file that once had mode 100755 and an env_shebang line, whose
    EXEMPTIONS grant survived after the file was fixed (mode dropped,
    shebang removed) -- the grant now excuses nothing."""
    repo = _init_repo(tmp_path)
    (repo / "coordinator").mkdir()
    fixed = repo / "coordinator" / "fixed-tool.py"
    fixed.write_text("print('hello')\n", encoding="utf-8")
    _commit_all(repo)

    repo_key = repo_key_for_root(repo)
    monkeypatch_exemptions = {
        "env_shebang": {repo_key: {"coordinator/fixed-tool.py": "stale grant"}},
    }
    orig = check_posix_exec_assumptions.EXEMPTIONS
    check_posix_exec_assumptions.EXEMPTIONS = monkeypatch_exemptions
    try:
        ok, msg = check_no_stale_exemptions(repo)
    finally:
        check_posix_exec_assumptions.EXEMPTIONS = orig

    assert ok is False, msg
    assert "STALE EXEMPTIONS" in msg
    assert "env_shebang" in msg
    assert "coordinator/fixed-tool.py" in msg


def test_check_no_stale_exemptions_passes_when_file_still_offends(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / "coordinator").mkdir()
    live = repo / "coordinator" / "still-live.py"
    live.write_text("#!/usr/bin/env python3\nprint('hi')\n", encoding="utf-8")
    _commit_all(repo)

    repo_key = repo_key_for_root(repo)
    monkeypatch_exemptions = {
        "env_shebang": {repo_key: {"coordinator/still-live.py": "a live grant"}},
    }
    orig = check_posix_exec_assumptions.EXEMPTIONS
    check_posix_exec_assumptions.EXEMPTIONS = monkeypatch_exemptions
    try:
        ok, msg = check_no_stale_exemptions(repo)
    finally:
        check_posix_exec_assumptions.EXEMPTIONS = orig

    assert ok is True, msg


def test_check_no_stale_exemptions_is_repo_scoped(tmp_path: Path) -> None:
    """A grant declared for a different repo key must never be checked
    against `repo`'s own tree, same repo-scoping discipline as
    check_no_stale_exempt_prefixes."""
    repo = _init_repo(tmp_path)
    (repo / "clean.py").write_text("x = 1\n", encoding="utf-8")
    _commit_all(repo)

    orig = check_posix_exec_assumptions.EXEMPTIONS
    check_posix_exec_assumptions.EXEMPTIONS = {
        "env_shebang": {"some_other_repo": {"nonexistent/path.py": "not ours"}},
    }
    try:
        ok, msg = check_no_stale_exemptions(repo)
    finally:
        check_posix_exec_assumptions.EXEMPTIONS = orig

    assert ok is True, msg
    assert "no EXEMPTIONS entries declared" in msg


def test_scan_apply_exemptions_false_ignores_exemptions_but_keeps_prefix_exclusion(tmp_path: Path) -> None:
    """`scan(root, apply_exemptions=False)` must skip per-file EXEMPTIONS
    subtraction while still honoring EXEMPT_PREFIXES -- the two mechanisms
    are deliberately independent (module docstring), and
    check_no_stale_exemptions relies on this precise split."""
    repo = _init_repo(tmp_path)
    (repo / "coordinator").mkdir()
    exempt_file = repo / "coordinator" / "exempt-tool.py"
    exempt_file.write_text("#!/usr/bin/env python3\nprint('hi')\n", encoding="utf-8")
    _commit_all(repo)

    repo_key = repo_key_for_root(repo)
    orig = check_posix_exec_assumptions.EXEMPTIONS
    check_posix_exec_assumptions.EXEMPTIONS = {
        "env_shebang": {repo_key: {"coordinator/exempt-tool.py": "granted"}},
    }
    try:
        with_exemptions = scan(repo)
        without_exemptions = scan(repo, apply_exemptions=False)
    finally:
        check_posix_exec_assumptions.EXEMPTIONS = orig

    assert "coordinator/exempt-tool.py" not in with_exemptions["env_shebang"]
    assert "coordinator/exempt-tool.py" in without_exemptions["env_shebang"]


_SCRIPT_DIRS = ("coordinator/bin/", "coordinator_core/benchmarks/")


def _tracked_script_modes() -> dict[str, str]:
    out = subprocess.run(
        ["git", "-C", str(_REPO_ROOT), "ls-files", "-s", "--", *_SCRIPT_DIRS],
        capture_output=True, text=True, encoding="utf-8", check=True,
        creationflags=_NO_WINDOW,
    ).stdout
    modes: dict[str, str] = {}
    for line in out.splitlines():
        meta, _, path = line.partition("\t")
        if path.endswith(".py") and path.count("/") == 2:
            modes[path] = meta.split()[0]
    return modes


def _has_shebang(relpath: str) -> bool:
    with (_REPO_ROOT / relpath).open("rb") as fh:
        return fh.read(2) == b"#!"


def test_tracked_bin_scripts_agree_with_exec_bit_policy() -> None:
    """Policy: coordinator/bin and benchmarks `.py` scripts are
    run as `python <path>`, so a shebang is vestigial and the exec bit stays
    off. A shebang survives only as a named env_shebang EXEMPTION (e.g. the
    byte-copied claude-author.py); a 100755 entry without any shebang is
    meaningless."""
    from coordinator_core.ops.check_posix_exec_assumptions import is_py_entrypoint

    exempt = EXEMPTIONS["env_shebang"][REPO_PROJECT_MAKIMA]
    stray, bitten = [], []
    for path, mode in sorted(_tracked_script_modes().items()):
        shebang = _has_shebang(path)
        text = (_REPO_ROOT / path).read_text(encoding="utf-8", errors="replace")
        if shebang and path not in exempt and not is_py_entrypoint(path, text):
            stray.append(path)
        if mode == "100755" and not shebang:
            bitten.append(path)
    assert not stray, (
        "shebanged script outside the exec-bit policy (strip the shebang line; "
        f"never restore +x or widen the baseline): {stray}"
    )
    assert not bitten, f"100755 script with no shebang: {bitten}"


def test_real_tree_no_stale_exemptions(real_tree_scans) -> None:
    """AC13's real-tree wiring proof, mirroring
    test_real_tree_ratchets_clean_against_committed_baseline and
    test_check_no_stale_exempt_prefixes_flags_stale_file_based_prefix's
    sibling real-tree assertion: every EXEMPTIONS entry granted for
    agent_klabauter in THIS repo must still produce a live hit for its
    class once EXEMPTIONS is disabled. This is the exact check that caught
    the two struck coordinator/scripts/lib/invoking-shell-bash4-probe.sh /
    coordinator/bin/tests/test-bin-sh-polyglot-direct-invocation.sh grants
    during this chunk's own execution (2026-08-14) -- both files had lost
    their exec bit/shebang with no corresponding EXEMPTIONS prune."""
    ok, msg = check_no_stale_exemptions(_REPO_ROOT, precomputed_raw=real_tree_scans[1])
    assert ok, msg


# ---------------------------------------------------------------------------
# Two-leg pair: a top-level __main__ .py in coordinator/bin, bin, scripts.
# ---------------------------------------------------------------------------

_ENTRYPOINT_SRC = (
    "#!/usr/bin/env python3\n"
    "def main():\n    pass\n\n\n"
    'if __name__ == "__main__":\n    main()\n'
)


def _seed_entrypoint_shape(tmp_path: Path, relpath: str, text: str = _ENTRYPOINT_SRC) -> dict[str, list[str]]:
    repo = _init_repo(tmp_path)
    target = repo / relpath
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    _commit_all(repo, exec_paths=[relpath])
    return scan(repo)


@pytest.mark.parametrize("parent", ["coordinator/bin", "bin", "scripts"])
def test_py_entrypoint_is_not_env_shebang_or_mode_100755(tmp_path: Path, parent) -> None:
    result = _seed_entrypoint_shape(tmp_path, f"{parent}/x.py")

    assert f"{parent}/x.py" not in result["env_shebang"]
    assert f"{parent}/x.py" not in result["mode_100755"]


def test_py_entrypoint_test_prefixed_file_is_still_a_violation(tmp_path: Path) -> None:
    result = _seed_entrypoint_shape(tmp_path, "coordinator/bin/test_x.py")

    assert "coordinator/bin/test_x.py" in result["env_shebang"]
    assert "coordinator/bin/test_x.py" in result["mode_100755"]


def test_py_entrypoint_nested_file_is_still_a_violation(tmp_path: Path) -> None:
    result = _seed_entrypoint_shape(tmp_path, "coordinator/bin/sub/x.py")

    assert "coordinator/bin/sub/x.py" in result["env_shebang"]
    assert "coordinator/bin/sub/x.py" in result["mode_100755"]


def test_py_entrypoint_without_main_guard_is_still_a_violation(tmp_path: Path) -> None:
    result = _seed_entrypoint_shape(
        tmp_path, "coordinator/bin/x.py", "#!/usr/bin/env python3\nprint('x')\n"
    )

    assert "coordinator/bin/x.py" in result["env_shebang"]
    assert "coordinator/bin/x.py" in result["mode_100755"]


def test_py_entrypoint_outside_the_three_dirs_is_still_a_violation(tmp_path: Path) -> None:
    result = _seed_entrypoint_shape(tmp_path, "tools/x.py")

    assert "tools/x.py" in result["env_shebang"]
    assert "tools/x.py" in result["mode_100755"]


def test_py_entrypoint_exemption_does_not_reach_extensionless_exec(tmp_path: Path) -> None:
    result = _seed_entrypoint_shape(tmp_path, "bin/x", _ENTRYPOINT_SRC)

    assert "bin/x" in result["extensionless_exec"]
    assert "bin/x" in result["env_shebang"]


def test_is_py_entrypoint_predicate_edges() -> None:
    from coordinator_core.ops.check_posix_exec_assumptions import is_py_entrypoint

    guard = 'if __name__ == "__main__":\n    pass\n'
    assert is_py_entrypoint("scripts/a.py", guard)
    assert not is_py_entrypoint("scripts/a.py", "    " + guard)
    assert not is_py_entrypoint("scripts/a.sh", guard)
    assert not is_py_entrypoint("a/scripts/a.py", guard)


def _find_git_bash():
    import os
    import shutil

    found = shutil.which("bash")
    if found and "system32" not in found.lower():
        return found
    git = shutil.which("git")
    if git:
        for rel in ("../../bin/bash.exe", "../bin/bash.exe"):
            cand = (Path(git).parent / rel).resolve()
            if cand.is_file():
                return str(cand)
    return None


def test_shebanged_script_run_by_bare_path_in_bash_runs_python_or_fails_loud(tmp_path: Path) -> None:
    """On a box where `env python3` resolves to a Store alias stub or nothing,
    a bare-path run must fail non-zero with a message, never exit 0 silently."""
    bash = _find_git_bash()
    if bash is None:
        pytest.skip("bash is absent")
    sentinel = "BARE_PATH_SENTINEL_7f3a"
    script = tmp_path / "probe_entry.py"
    script.write_text(
        f"#!/usr/bin/env python3\nprint({sentinel!r})\n", encoding="utf-8", newline="\n"
    )
    script.chmod(0o755)

    proc = subprocess.Popen(
        [bash, "-c", f'"{script.as_posix()}"'],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=str(tmp_path),
        creationflags=_NO_WINDOW,
    )
    try:
        out, err = proc.communicate(timeout=20)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        pytest.fail("bare-path run of a shebanged script hung past 20s")

    if sentinel in out:
        assert proc.returncode == 0, err
    else:
        assert proc.returncode != 0, "exited 0 without running the script"
        assert err.strip(), "failed non-zero but printed no error"
