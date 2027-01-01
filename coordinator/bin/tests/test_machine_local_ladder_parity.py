"""test_machine_local_ladder_parity — cross-implementation settings-home ladder
coverage for the three independently-authored `claude-machine-local.{sh,ps1}`
consumer templates plus the Python wrapper's `_settings_home()`.

Spec backlink: docs/plans/2026-05-20-portable-code-substrate.md §5.2/§5.3
No automated ladder-parity test existed for the
`.sh`/`.ps1` templates; only the Python wrapper's ladder was regression-tested
(test_claude_machine_local.py's `test_settings_home_*` trio). Finding 1 and
Finding 2 in the same review are concrete instances of the drift-undetected
class this test exists to catch — the `.sh` and `.ps1` ladders are hand-
duplicated (they cannot import coordinator/lib/settings-home.sh per the
standalone-portability constraint), so nothing previously caught them
diverging from the canonical two-rung precedence.

Approach: source/dot-source the real template files under three env
scenarios (COORDINATOR_SETTINGS_HOME set; CLAUDE_HOME set; neither set), with
a fake `python3` shim on PATH that captures the reader path the script
composed (`<settings-home>/bin/_machine_local.py`) instead of actually
invoking the reader. This exercises the real ladder-computation lines in
each file — only the Python interpreter is faked — and derives the resolved
settings-home from the captured reader path for comparison against the
canonical formula.

`.ps1` coverage SKIPS gracefully (not fails) when `pwsh` is not on PATH — CI
machines may lack a PowerShell runtime.
"""
from __future__ import annotations

import os
import posixpath
import shutil
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

# Spawns a real external process; runs at cadence gates, not per-commit.
# Spawn ratchet: coordinator_core/tests/test_no_new_spawning_tests.py
pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]

_THIS = Path(__file__).resolve()
_TESTS_DIR = _THIS.parent
_BIN_DIR = _TESTS_DIR.parent

for _p in (str(_BIN_DIR / "lib"),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# `claude-machine-local.{sh,ps1}` are DoE-owned templates
# (coordinator-content-repo/coordinator/templates/bin/) -- they are NOT vendored into
# agent-klabauter's own tree (same D5-shaped split as canonical-structure.yaml; see
# coordinator_core/install/scaffold_structure.py module docstring). A prior
# `Path(__file__).../ "templates" / "bin"` resolution here assumed a
# monorepo layout that never held on this checkout -- resolve via
# `coordinator_registry.content_root()`, the same sibling-repo resolution ladder
# `test_agent_helper_shim_doe_corpus_coverage.py` uses, and skip (not fail)
# when the coordinator-content-repo checkout is unresolvable on this machine/persona.
try:
    import coordinator_registry  # noqa: E402
except Exception as _coordinator_registry_import_exc:  # noqa: E402
    pytest.skip(
        "coordinator_registry unimportable (coordinator-content-repo root unresolvable at "
        f"import time): {_coordinator_registry_import_exc}",
        allow_module_level=True,
    )


def _resolve_doe_templates_bin_dir() -> Path:
    try:
        root = coordinator_registry.content_root()
    except Exception as exc:  # coordinator_registry._DoeUnresolvable, etc.
        pytest.skip(f"coordinator-content-repo root unresolvable via coordinator_registry.content_root(): {exc}", allow_module_level=True)
    p = Path(root) / "coordinator" / "templates" / "bin"
    if not p.is_dir():
        pytest.skip(f"resolved DoE root has no coordinator/templates/bin/ at {p}; skipping ladder-parity check", allow_module_level=True)
    return p


_TEMPLATES_BIN_DIR = _resolve_doe_templates_bin_dir()
_SH_SCRIPT = _TEMPLATES_BIN_DIR / "claude-machine-local.sh"
_PS1_SCRIPT = _TEMPLATES_BIN_DIR / "claude-machine-local.ps1"

_PWSH = shutil.which("pwsh")

# Three env scenarios, matching test_claude_machine_local.py's Python-side
# ladder coverage (test_settings_home_override_wins /
# _honors_claude_home / _default_falls_back_to_home).
_SCENARIOS = [
    pytest.param(
        {"COORDINATOR_SETTINGS_HOME": "/tmp/ladder-override-home", "CLAUDE_HOME": "/tmp/ladder-claude-home-ignored"},
        "/tmp/ladder-override-home",
        id="coordinator-settings-home-wins",
    ),
    pytest.param(
        {"COORDINATOR_SETTINGS_HOME": "", "CLAUDE_HOME": "/tmp/ladder-claude-home"},
        # .sh composes this via plain bash "/"-string-concat (POSIX-literal
        # env value, no real filesystem lookup involved) -- posixpath.join
        # matches that, unlike os.path.join which on Windows leaves the "/"
        # prefix untouched but joins the suffix with "\".
        posixpath.join("/tmp/ladder-claude-home", ".agent-coordinator-settings"),
        id="claude-home-honored",
    ),
    pytest.param(
        {"COORDINATOR_SETTINGS_HOME": "", "CLAUDE_HOME": "", "HOME": "{tmp}/home", "USERPROFILE": "{tmp}/home"},
        "{tmp}/home/.agent-coordinator-settings",
        id="default-falls-back-to-home",
    ),
    pytest.param(
        {
            "COORDINATOR_SETTINGS_HOME": "",
            "CLAUDE_HOME": "",
            "HOME": "{tmp}/home",
            "USERPROFILE": "{tmp}/home",
            "SEED": ".coordinator-claude-settings",
        },
        "{tmp}/home/.coordinator-claude-settings",
        id="default-legacy-only-keeps-legacy",
    ),
]


def _scenario_env(env_overrides, expected, tmp_path):
    """Apply a scenario to a copy of os.environ; `{tmp}` is the test's tmp_path, `SEED` names a directory created under the fake home."""
    root = tmp_path.as_posix()
    env = dict(os.environ)
    env.pop("CLAUDE_MACHINE_LOCAL_SOURCED", None)
    for key, value in env_overrides.items():
        value = value.replace("{tmp}", root)
        if key == "SEED":
            (tmp_path / "home" / value).mkdir(parents=True)
        elif value == "":
            env.pop(key, None)
        else:
            env[key] = value
    return env, expected.replace("{tmp}", root)


def _skip_while_template_names_only_legacy(script: Path, expected: str) -> None:
    """Skip a new-name expectation while the DoE-owned template still hardcodes only the legacy default; it flips on once DoE ships the new name."""
    if expected.endswith(".agent-coordinator-settings") and ".agent-coordinator-settings" not in script.read_text(encoding="utf-8"):
        pytest.skip(f"{script.name} (DoE-owned) does not yet name .agent-coordinator-settings")


def _make_fake_python3(tmp_path: Path, capture_file: Path) -> Path:
    """Write a fake `python3` shim that captures argv[1] (the reader path)
    instead of actually invoking the reader, then exits 1 (clean absence —
    harmless: the caller's `keys` loop just finds no keys and exports
    nothing)."""
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir(exist_ok=True)
    shim = fake_bin / "python3"
    shim.write_text(
        textwrap.dedent(f"""\
            #!/usr/bin/env bash
            printf '%s' "$1" > "{capture_file}"
            exit 1
            """),
        encoding="utf-8",
    )
    shim.chmod(shim.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)

    # Windows is first-class here, and an extensionless bash script is not
    # invocable by pwsh's `Get-Command` (PATHEXT, not the executable bit,
    # decides). Without a `.cmd` twin the ladder silently resolved the REAL
    # python3.exe, which then failed on a path that does not exist -- so the
    # test reported "the ladder never reached the reader line" when what
    # actually happened is that it reached it with the wrong interpreter.
    if os.name == "nt":
        (fake_bin / "python3.cmd").write_text(
            "@echo off\r\n"
            # The space before `>` is load-bearing: `%~1>` makes cmd parse the
            # trailing `1>` as a stdout-redirect handle, and the capture file
            # comes out empty.
            f'echo %~1 > "{capture_file}"\r\n'
            "exit /b 1\r\n",
            encoding="utf-8",
        )
    return fake_bin


def _derive_settings_home(reader_path: str) -> str:
    r"""<settings-home>/bin/_machine_local.py -> <settings-home>.

    Both ladders reach here, and they do NOT agree on a separator.
    ``claude-machine-local.sh`` composes ``"$_ml_settings_home/bin/
    _machine_local.py"`` by plain "/" string-concat -- POSIX-separated on
    every host. ``claude-machine-local.ps1`` composes the same path with
    ``Join-Path``, which on Windows renders ``\`` -- so the captured value is
    ``C:\...\bin\_machine_local.py``, and a bare ``posixpath.dirname`` pair
    sees ONE component and returns ``""``. That is the whole of the .ps1
    half's parity failure: the ladder resolved correctly and the harness
    could not read its answer.

    So normalize the dialect first, then parse with ``posixpath`` -- not
    ``pathlib.Path``, which on Windows silently re-renders a POSIX-separated
    string with backslashes on ``str()`` and breaks the comparison against
    ``_SCENARIOS``'s (also POSIX) expected literals. ``_same_home`` canonicalizes
    the separator on the compare side for the same reason.
    """
    normalized = reader_path.replace("\\", "/")
    # A captured reader_path
    # with fewer than two path components after normalization (e.g. a shim
    # quoting bug that only captured a bare filename) used to fall through to
    # a silent `posixpath.dirname` x2 -> "" -- the exact failure shape the
    # docstring above says the OLD (pre-fix) code fell into for .ps1 output.
    # Fail loudly here instead of letting a future capture regression
    # masquerade as another empty-string parity mismatch.
    assert normalized.rstrip("/").count("/") >= 2, (
        f"reader_path has too few components to derive a settings-home from: "
        f"{reader_path!r} (normalized: {normalized!r}) -- expected "
        f"'<settings-home>/bin/_machine_local.py' or similar; this looks like "
        f"a capture bug in the fake python3 shim, not a real ladder answer."
    )
    return posixpath.dirname(posixpath.dirname(normalized))



def _same_home(resolved: str, expected: str) -> bool:
    r"""Compare two settings-home paths across path DIALECTS.

    git-bash renders a Windows drive path in MSYS form (`/c/Users/...`) while
    the canonical Python-side resolver that built `_SCENARIOS`'s expectation
    renders it natively (`C:\Users\...`). Both name the same directory, so
    comparing them as raw strings failed the default (no-env) scenario on
    Windows only -- a dialect difference reported as a ladder disagreement.
    """
    def _canon(value: str) -> str:
        value = value.replace("\\", "/")
        if len(value) > 2 and value[0] == "/" and value[2] == "/" and value[1].isalpha():
            value = value[1] + ":" + value[2:]
        return value.rstrip("/").lower()

    return _canon(resolved) == _canon(expected)


def test_derive_settings_home_normalizes_unc_reader_path():
    # A direct unit test of
    # _derive_settings_home against a UNC-rooted reader path
    # (`\\server\share\...`), not exercised by either subprocess round-trip
    # above. The blanket `\` -> `/` replace turns the UNC path into
    # `//server/share/...`, which is exactly the cross-dialect shape
    # `_same_home`'s own docstring calls out as the bug class this file
    # exists to catch.
    reader_path = r"\\server\share\home\.coordinator-claude-settings\bin\_machine_local.py"
    resolved = _derive_settings_home(reader_path)
    assert resolved == "//server/share/home/.coordinator-claude-settings"


@pytest.mark.parametrize("env_overrides,expected_settings_home", _SCENARIOS)
def test_sh_ladder_matches_canonical_precedence(tmp_path, env_overrides, expected_settings_home):
    capture_file = tmp_path / "captured-reader-path.txt"
    fake_bin = _make_fake_python3(tmp_path, capture_file)

    env, expected_settings_home = _scenario_env(env_overrides, expected_settings_home, tmp_path)
    _skip_while_template_names_only_legacy(_SH_SCRIPT, expected_settings_home)
    # `os.pathsep`, not a literal ":" -- on Windows the separator is ";" and a
    # colon-joined value makes the whole prepended entry unresolvable, so the
    # fake shim is never found and the real python3 answers instead.
    env["PATH"] = f"{fake_bin}{os.pathsep}{env.get('PATH', '')}"

    result = subprocess.run(
        ["bash", "-c", f"source '{_SH_SCRIPT}'"],
        env=env, capture_output=True, text=True,
    )
    assert capture_file.exists(), (
        f"Fake python3 shim was never invoked — .sh ladder did not reach the "
        f"reader-invocation line. stderr: {result.stderr!r}"
    )
    reader_path = capture_file.read_text(encoding="utf-8").strip()
    resolved = _derive_settings_home(reader_path)
    assert _same_home(resolved, expected_settings_home), (
        f".sh resolved settings-home {resolved!r}, expected {expected_settings_home!r} "
        f"(env: {env_overrides!r}, stderr: {result.stderr!r})"
    )


@pytest.mark.skipif(_PWSH is None, reason="pwsh not on PATH — cannot exercise .ps1 ladder")
@pytest.mark.parametrize("env_overrides,expected_settings_home", _SCENARIOS)
def test_ps1_ladder_matches_canonical_precedence(tmp_path, env_overrides, expected_settings_home):
    capture_file = tmp_path / "captured-reader-path.txt"
    fake_bin = _make_fake_python3(tmp_path, capture_file)
    # pwsh's Get-Command PATH lookup on POSIX honors the executable bit
    # regardless of extension, so the bash shim above is invocable directly.

    env, expected_settings_home = _scenario_env(env_overrides, expected_settings_home, tmp_path)
    _skip_while_template_names_only_legacy(_PS1_SCRIPT, expected_settings_home)
    # `os.pathsep`, not a literal ":" -- on Windows the separator is ";" and a
    # colon-joined value makes the whole prepended entry unresolvable, so the
    # fake shim is never found and the real python3 answers instead.
    env["PATH"] = f"{fake_bin}{os.pathsep}{env.get('PATH', '')}"

    result = subprocess.run(
        [_PWSH, "-NoProfile", "-NonInteractive", "-Command", f". '{_PS1_SCRIPT}'"],
        env=env, capture_output=True, text=True,
    )
    assert capture_file.exists(), (
        f"Fake python3 shim was never invoked — .ps1 ladder did not reach the "
        f"reader-invocation line. stderr: {result.stderr!r}"
    )
    reader_path = capture_file.read_text(encoding="utf-8").strip()
    resolved = _derive_settings_home(reader_path)
    assert _same_home(resolved, expected_settings_home), (
        f".ps1 resolved settings-home {resolved!r}, expected {expected_settings_home!r} "
        f"(env: {env_overrides!r}, stderr: {result.stderr!r})"
    )
