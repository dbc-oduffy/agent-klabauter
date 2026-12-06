"""Tests for `_write_bump_sink_shapes.translate_msys_path` /
`.resolve_relative` (C1, `docs/plans/2026-08-07-guard-posix-path-rerooting.md`).

Simulation technique follows the precedent in
`coordinator_core/write_guards/tests/test_windows_platform_simulation.py`:
the module's own `_host_is_windows` seam drives the Windows/POSIX branch,
and `monkeypatch.setattr(os, "path", ntpath)` swaps in the stdlib's `ntpath`
module for native path semantics on any host -- `ntpath` is pure lexical
string manipulation off-Windows too, so this exercises the SAME
`isabs`/`join` code paths a real Windows interpreter takes.

AC1 is the load-bearing case here: it reifies the pre-3.13 (`isabs` True,
verbatim-then-`realpath`) route and the 3.13+ (`isabs` False, `join`-based
re-rooting) route as a PARAMETER over one seam
(`os.path.isabs`/`ntpath.isabs`), rather than requiring a three-interpreter
run to prove the fix is version-independent. Both parametrized cases must
produce the identical native path for the plan's own named incident string,
`/x/agent-klabauter/scratch/t.txt`.
"""

from __future__ import annotations

import ntpath
import os
import posixpath

import pytest

from coordinator_core.bash_guards import _write_bump_sink_shapes as shapes


@pytest.fixture()
def _windows_ntpath(monkeypatch):
    monkeypatch.setattr(shapes, "_host_is_windows", lambda: True)
    monkeypatch.setattr(os, "path", ntpath)


@pytest.fixture()
def _posix_host(monkeypatch):
    """Simulated POSIX host: `_host_is_windows()` forced False AND `os.path`
    swapped to `posixpath` -- the mirror image of `_windows_ntpath` above.
    `translate_msys_path` is IDENTITY on this branch and never touches
    `os.path` itself, but `resolve_relative`'s own `expanduser`/`isabs`/
    `join` calls do reach `os.path`, and this session's own interpreter is
    a live Windows host (`os.path` is `ntpath` by default here) -- without
    this swap, AC4's `os.path.join` calls would silently take the WRONG
    (backslash) native semantics regardless of what `_host_is_windows()`
    reports, exactly the version/host-dependent divergence this whole
    module exists to eliminate. `posixpath` is pure lexical string
    manipulation on any host, same rationale as the `ntpath` swap."""
    monkeypatch.setattr(shapes, "_host_is_windows", lambda: False)
    monkeypatch.setattr(os, "path", posixpath)


@pytest.mark.parametrize("isabs_seam", [True, False])
def test_resolve_relative_version_independent_for_msys_absolute_target(
    _windows_ntpath, monkeypatch, isabs_seam
):
    """The module's own `isabs` seam is forced to BOTH True (the pre-3.13
    route: the translated target is already absolute, returned verbatim)
    and False (the 3.13+ route: `os.path.join(base, expanded)` is taken) --
    and both must produce the IDENTICAL native path. This is the proof that
    translating `base`/`target` BEFORE either stdlib call sees them makes
    the fix version-independent by construction, not by test-matrix luck."""
    monkeypatch.setattr(os.path, "isabs", lambda p: isabs_seam)
    result = shapes.resolve_relative(
        "/x/agent-klabauter", "/x/agent-klabauter/scratch/t.txt"
    )
    assert result == "C:\\agent-klabauter\\scratch\\t.txt"


def test_resolve_relative_end_to_end_on_live_interpreter(monkeypatch):
    monkeypatch.setattr(shapes, "_host_is_windows", lambda: True)
    monkeypatch.setattr(os, "path", ntpath)
    result = shapes.resolve_relative(
        "/x/agent-klabauter", "/x/agent-klabauter/scratch/t.txt"
    )
    assert result == "C:\\agent-klabauter\\scratch\\t.txt"


def test_translate_msys_path_drive_mount_to_native(_windows_ntpath):
    assert shapes.translate_msys_path("/c/Users/example-operator/x.txt") == "C:\\Users\\example-operator\\x.txt"


def test_translate_msys_path_bare_drive_mount(_windows_ntpath):
    assert shapes.translate_msys_path("/c") == "C:\\"


def test_translate_msys_path_leaves_native_drive_absolute_unchanged(_windows_ntpath):
    assert (
        shapes.translate_msys_path("C:\\Users\\example-operator\\x.txt")
        == "C:\\Users\\example-operator\\x.txt"
    )
    assert shapes.translate_msys_path("C:/Users/example-operator/x.txt") == "C:/Users/example-operator/x.txt"


def test_translate_msys_path_leaves_relative_path_unchanged(_windows_ntpath):
    assert shapes.translate_msys_path("scratch/t.txt") == "scratch/t.txt"


@pytest.mark.parametrize(
    "path",
    ["/tmp/x", "/x/foo", "/c/Users/x", "relative/path.txt"],
)
def test_translate_msys_path_identity_on_posix(_posix_host, path):
    assert shapes.translate_msys_path(path) == path


def test_resolve_relative_posix_relative_target(_posix_host):
    assert shapes.resolve_relative("/x/agent-klabauter", "scratch/t.txt") == (
        "/x/agent-klabauter/scratch/t.txt"
    )


def test_resolve_relative_posix_absolute_target(_posix_host):
    assert (
        shapes.resolve_relative("/x/agent-klabauter", "/x/other/t.txt")
        == "/x/other/t.txt"
    )


def test_resolve_relative_posix_never_returns_none(_posix_host):
    for target in ["/tmp/x", "/x/foo", "/c/Users/x", "relative/path.txt", ""]:
        assert shapes.resolve_relative("/x/agent-klabauter", target) is not None


@pytest.mark.parametrize(
    "path",
    ["/tmp/x", "//server/share", "/cygdrive/c/x"],
)
def test_translate_msys_path_untranslatable_on_windows_returns_none(
    _windows_ntpath, path
):
    assert shapes.translate_msys_path(path) is None


@pytest.mark.parametrize(
    "target",
    ["/tmp/x", "//server/share", "/cygdrive/c/x"],
)
def test_resolve_relative_untranslatable_target_returns_none(_windows_ntpath, target):
    assert shapes.resolve_relative("/x/agent-klabauter", target) is None


def test_resolve_relative_untranslatable_base_returns_none(_windows_ntpath):
    assert shapes.resolve_relative("/tmp/wherever", "scratch/t.txt") is None


# ─── P046-C1 -- mixed-separator write-sink deny: reproduction + diagnosis ───
#
# DIAGNOSIS (this row's Exit criterion (a)(ii) branch -- the reproduction
# below shows the mechanism the Problem section hypothesized is NOT what
# happens, so no fix lands here; see `_write_bump_sink_shapes.nearest_
# existing_ancestor`, unedited).
#
# `resolve_relative` genuinely CAN construct a mixed-`\`/`/` string: when
# `target` is a plain relative token (`"scratch/t.txt"`, untouched by
# `translate_msys_path`'s "Windows, no leading `/`: unchanged" branch) and
# `base` is already native-backslash form, `_native_path().join` (`ntpath.
# join` under the `_windows_ntpath` fixture, which drives BOTH `os.path`
# and `_native_path()` to `ntpath` per F6/AC2) concatenates a backslash
# separator between them while leaving the target's own forward slashes
# untouched -- `"C:\\agent-klabauter\\scratch/t.txt"` below.
#
# But that mixed string is this guard's OWN write-sink TARGET, and the one
# and only consumer of a not-yet-existing target is `nearest_existing_
# ancestor` -- and its FIRST statement is `os.path.normpath(path)`, called
# ONCE, before the directory-existence walk or any downstream gitdir/
# common-dir comparison ever sees the string. `ntpath.normpath` folds `/`
# to `\` (its `altsep` handling) exactly as readily as a pure-backslash
# input, so the mixed and pure-backslash spellings of the identical target
# normalize to the IDENTICAL string and walk to the IDENTICAL nearest
# existing ancestor -- proven directly below, not inferred. On a real
# Windows host (where `os.path` IS `ntpath`), the mixing this test
# reproduces is therefore invisible by the time any comparison this guard's
# own-repo escape depends on ever runs; separator mixing at this join site
# is not the mechanism behind the write-sink deny the source handoff
# suspected.
def test_resolve_relative_can_construct_mixed_separator_target(_windows_ntpath):
    result = shapes.resolve_relative("/x/agent-klabauter", "scratch/t.txt")
    assert result == "C:\\agent-klabauter\\scratch/t.txt"


def test_nearest_existing_ancestor_normalizes_mixed_separator_target_before_any_walk(
    _windows_ntpath, monkeypatch
):
    """The diagnosis half of AC2/AC3: `nearest_existing_ancestor` walks the
    MIXED-separator target from the test above to the IDENTICAL ancestor a
    pure-backslash spelling of the same path would reach -- proving the
    mixing this module can produce never survives past `nearest_existing_
    ancestor`'s own leading `os.path.normpath` call to reach the
    directory-existence check or the guard's own-repo common-dir comparison
    downstream. `os.path.isdir` is stubbed to a closed fake-filesystem
    registry (never a real POSIX `os.stat`, which would treat a literal
    backslash as a filename character rather than a separator and produce a
    POSIX-artifact miss of exactly the kind F6 warns a repro must not rest
    on) so this proves the NORMALIZED-STRING-level claim, not a filesystem
    coincidence of the box this suite happens to run on."""
    existing = {"C:\\agent-klabauter"}
    monkeypatch.setattr(os.path, "isdir", lambda p: p in existing)

    mixed = shapes.resolve_relative("/x/agent-klabauter", "scratch/t.txt")
    pure = shapes.resolve_relative("/x/agent-klabauter", "scratch\\t.txt")
    assert mixed == "C:\\agent-klabauter\\scratch/t.txt"
    assert pure == "C:\\agent-klabauter\\scratch\\t.txt"
    assert mixed != pure

    mixed_ancestor = shapes.nearest_existing_ancestor(mixed)
    pure_ancestor = shapes.nearest_existing_ancestor(pure)
    assert mixed_ancestor == pure_ancestor == "C:\\agent-klabauter"


def test_mixed_separator_seams_both_ntpath_and_spellings_compare_equal(
    _windows_ntpath, monkeypatch
):
    """Both seams are on `ntpath` (`_native_path()` via `_host_is_windows`,
    `os.path` via the fixture), so the mixed spelling is a real Windows-shape
    input, not a seam-split artifact. A not-yet-existing multi-level target
    resolves to the same normalized, case-folded string and the same nearest
    existing ancestor as its all-backslash spelling -- the own-repo
    comparison downstream never sees the mixing."""
    assert shapes._native_path() is ntpath and os.path is ntpath
    existing = {"C:\\agent-klabauter"}
    monkeypatch.setattr(os.path, "isdir", lambda p: p in existing)

    mixed = shapes.resolve_relative("/x/agent-klabauter", "new/deeper\\t.txt")
    pure = shapes.resolve_relative("/x/agent-klabauter", "new\\deeper\\t.txt")
    assert mixed != pure
    assert ntpath.normcase(ntpath.normpath(mixed)) == ntpath.normcase(
        ntpath.normpath(pure)
    )
    assert (
        shapes.nearest_existing_ancestor(mixed)
        == shapes.nearest_existing_ancestor(pure)
        == "C:\\agent-klabauter"
    )
