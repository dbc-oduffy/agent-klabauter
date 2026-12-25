"""Shell write candidates preserve variable binding and path resolution."""

from __future__ import annotations
import importlib.util
import pytest
from coordinator_core.bash_guards import bump_outside_repo_write as guard
from coordinator_core.bash_guards import _write_bump_applicability as applicability

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]
_GRAMMAR_PRESENT = all(
    importlib.util.find_spec(name) is not None
    for name in ("tree_sitter", "tree_sitter_pwsh")
)
requires_powershell_grammar = pytest.mark.skipif(
    not _GRAMMAR_PRESENT,
    reason="PowerShell grammar package not installed; C8 declares it in pyproject.toml.",
)


@pytest.fixture(autouse=True)
def _clean_bump_env(monkeypatch, tmp_path):
    """Same isolation `test_bump_foreign_repo_write.py` uses -- this module
    also reads `os.environ` directly, never an injected `env` dict.

    `COORDINATOR_SETTINGS_HOME` is `setenv`'d to an isolated `tmp_path`
    subdirectory rather than `delenv`'d (binds AC13, DoE finding-#6-adjacent
    test-isolation gap): with it and `CLAUDE_HOME`/`HOME`/`USERPROFILE` all
    absent, `_settings_home_dir_from_env` returns `""`, which -- now that
    C1/C2 have landed the settings-home anchor -- would make that anchor
    silently no-op in exactly this suite (the one meant to exercise the
    write-confinement guards it now primarily resolves through), and any
    settings-home write this suite's own fixtures trigger would otherwise
    land in the developer's real `~/.coordinator-claude-settings/
    agent-klabauter/`. Isolated per-test via `tmp_path`, matching every
    other isolation root this fixture builds.

    ALSO repoints the SHARED classifier's recognized-temp-root primitives
    (`_write_bump_applicability.tempfile.gettempdir()` AND its
    `_posix_tmp_literal()` seam -- this guard no longer owns a `tempfile`
    reference of its own; it delegates entirely to that shared module's
    `target_is_bare_temp_scratch`) to sentinel directories under `tmp_path`,
    distinct from the fixture repos built elsewhere under the SAME
    `tmp_path`: pytest's own `tmp_path` lives under the REAL system temp dir
    on every platform this suite runs on, so without this repoint every
    "outside repo" candidate this file's other fixtures build would ALSO
    resolve under the real system temp and get silently exempted by this
    guard's own AC9 carve-out -- not a guard bug, a test-isolation
    necessity. `_posix_tmp_literal` specifically must ALSO be repointed
    (not just `gettempdir()`): on a platform where `tmp_path` defaults to
    living directly under `/tmp` (Linux with no `TMPDIR` set), the shared
    classifier's unconditional `os.path.realpath("/tmp")` candidate would
    otherwise still catch every fixture path regardless of the
    `gettempdir()` patch. DoE finding #6 describes this exact hazard as
    reproducing in this fixture ("patches ONE of two candidates"); it does
    NOT reproduce here -- both `gettempdir()` and `_posix_tmp_literal()`
    were already repointed together before this dispatch (see the two
    `monkeypatch.setattr` calls below), so `gettempdir()` and the `/tmp`
    literal never collapse to one unpatched root on Linux CI. The one test
    that exercises the REAL AC9 system-temp carve-out
    (`test_ac9_system_temp_write_never_bumps`) explicitly re-points both
    back."""
    for var in (
        "CLAUDE_PROJECT_DIR",
        "CLAUDE_HOME",
        "HOME",
        "USERPROFILE",
        "MACHINE_LOCAL_REGISTRY_DIR",
        "TMPDIR",
        "TEMP",
        "TMP",
    ):
        monkeypatch.delenv(var, raising=False)
    isolated_settings_home = tmp_path / "isolated-settings-home"
    isolated_settings_home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(isolated_settings_home))
    fake_system_temp = tmp_path / "not-the-real-system-temp"
    fake_system_temp.mkdir()
    monkeypatch.setattr(applicability.tempfile, "gettempdir", lambda: str(fake_system_temp))
    monkeypatch.setattr(applicability, "_posix_tmp_literal", lambda: str(fake_system_temp))


def test_variable_used_as_path_prefix_is_not_treated_as_unexpanded_shape():
    """`$D/out.txt` is a variable used as part of a larger path -- plausibly
    a real path once expanded -- so the new shape-only branch must not
    fire on it; whether the rest of the guard bumps is governed by the
    existing (unrelated) literal-resolution behavior, not this check."""
    assert not guard._is_unexpanded_variable_target("$D/out.txt")
    assert not guard._is_unexpanded_variable_target("out-$D.txt")
    assert guard._is_unexpanded_variable_target("$D")
    assert guard._is_unexpanded_variable_target("${D}")
    assert guard._is_unexpanded_variable_target('"$D"')


@pytest.mark.parametrize(
    "cmd",
    [
        "D=/x/proj/tasks/x; mkdir -p $D; echo hi > $D/pass-1.log",
        'export D="/tmp/y" && mkdir -p "$D"',
        "for D in a b; do touch $D; done",
        "read -r D && mkdir ${D}",
        "local D=1; mkdir $D",
    ],
)
def test_variable_assigned_earlier_in_the_command_is_not_unexpanded(cmd):
    """coordinator-content-repo-4d, 2026-09-23: `D=...; mkdir -p $D` was denied as
    "'$D' did not expand -- the variable was never set"."""
    assert "D" in guard._names_assigned_in(cmd)
    assert not guard._is_unexpanded_variable_target("$D", guard._names_assigned_in(cmd))


def test_unassigned_variable_still_matches_with_other_names_assigned():
    assigned = guard._names_assigned_in("E=1; mkdir $D")
    assert guard._is_unexpanded_variable_target("$D", assigned)


def test_ac5_both_twins_resolve_relative_agree():
    from coordinator_core.bash_guards import bump_foreign_repo_write as foreign_guard

    base = "C:\\base\\dir"
    for target in ("/c/Users/x/file.txt", "relative/x.txt", "/tmp/x", "", "/c"):
        assert guard._resolve_relative(base, target) == foreign_guard._resolve_relative(
            base, target
        )
    assert guard._resolve_relative is foreign_guard._resolve_relative


def test_payload_relative_target_after_unresolved_cd_yields_no_candidate(tmp_path):
    cmd = "cd $ELSEWHERE && python3 - <<'EOF'\nopen('x.py','w').write('x')\nEOF\n"
    assert list(guard._iter_write_sink_candidates(cmd, str(tmp_path))) == []
