"""Ratchet: the settings-home rename leaves no unmigrated path literal and no divergent resolver copy.

Two legs. (1) A tracked, non-test code file that names the legacy settings directory must also name
the new one, or sit in `_LEGACY_ONLY_ALLOWED` with a reason. (2) Every authored resolver copy
resolves the six `## Interface` states of the rename plan identically; each group runs in one
subprocess and the expectation is computed here from the rule, never from a resolver.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

NEW_NAME = ".agent-coordinator-settings"
LEGACY_NAME = ".coordinator-claude-settings"

_LEGACY_ONLY_ALLOWED = {
    ".abs-path-carve-outs.toml": "pinned fixture lines of tests that exercise the legacy directory; byte-identical by rule",
    "crates/agent-klabauter-run/src/emit/script/ask/size.js": "template text; `emit/land.rs::placed` writes this box's settings home over either name",
}

_CODE_SUFFIXES = (".py", ".c", ".h", ".sh", ".ps1", ".cmd", ".bat", ".toml", ".json", ".yaml", ".yml", ".js", ".ts")
_HISTORY_PREFIXES = ("state/", "archive/", "docs/", "scratch/", "tasks/", ".coordinator-local/")


def _is_test_path(rel: str) -> bool:
    parts = rel.split("/")
    name = parts[-1]
    return (
        "tests" in parts[:-1]
        or name.startswith("test_")
        or name.endswith(("_test.py", ".test.ts", ".test.js"))
        or name == "conftest.py"
        or rel.startswith("proof/cases/")
        or (parts[0] == "crates" and "cases" in parts[:-1])
    )


def _tracked_legacy_hits() -> list[str]:
    done = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "grep", "-lzIF", "-e", LEGACY_NAME, "--"]
        + [f"*{s}" for s in _CODE_SUFFIXES],
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert done.returncode in (0, 1), done.stderr
    return [p for p in done.stdout.split("\0") if p]


def test_non_test_code_naming_the_legacy_directory_also_names_the_new_one():
    offenders = []
    for rel in _tracked_legacy_hits():
        if rel.startswith(_HISTORY_PREFIXES) or _is_test_path(rel) or rel in _LEGACY_ONLY_ALLOWED:
            continue
        text = (REPO_ROOT / rel).read_text(encoding="utf-8", errors="replace")
        if NEW_NAME not in text:
            offenders.append(rel)
    assert not offenders, (
        f"files name {LEGACY_NAME} and never {NEW_NAME} (swept rows missed them, or add a reasoned "
        f"_LEGACY_ONLY_ALLOWED entry): {sorted(offenders)}"
    )


def test_legacy_only_allowlist_entries_are_live():
    hits = set(_tracked_legacy_hits())
    for rel in _LEGACY_ONLY_ALLOWED:
        assert rel in hits, f"{rel} no longer names {LEGACY_NAME}; drop it from _LEGACY_ONLY_ALLOWED"
        assert NEW_NAME not in (REPO_ROOT / rel).read_text(encoding="utf-8", errors="replace"), (
            f"{rel} names {NEW_NAME} too; drop it from _LEGACY_ONLY_ALLOWED"
        )


_STATES = ("new_only", "legacy_only", "both", "neither", "stale_legacy_override", "other_override")


def _expected(group: str, state: str, base: Path) -> str:
    new, legacy = base / NEW_NAME, base / LEGACY_NAME
    # `machine_local` has retired the legacy directory: never a default, an override used as given.
    if group == "machine_local":
        if state == "legacy_only":
            return str(new)
        if state == "stale_legacy_override":
            return str(legacy)
    if state in("new_only", "both", "neither", "stale_legacy_override"):
        return str(new)
    if state == "legacy_only":
        return str(legacy)
    return str(base / "elsewhere")


_CHILD = textwrap.dedent(
    '''
    import contextlib, importlib.util, io, json, os, sys
    from pathlib import Path

    repo = Path(sys.argv[1]); group = sys.argv[2]; scratch = Path(sys.argv[3])
    NEW, LEGACY = ".agent-coordinator-settings", ".coordinator-claude-settings"
    sys.path.insert(0, str(repo))

    def load(rel, name):
        spec = importlib.util.spec_from_file_location(name, repo / rel)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        return mod

    def make_fn():
        if group == "engine":
            from coordinator_core import _settings_home as m
            return m.settings_home
        if group == "lib":
            return load("coordinator/lib/settings_home.py", "g_lib").settings_home
        if group == "claude_home":
            return load("coordinator/lib/claude-home/_claude_home.py", "g_claude_home").settings_home
        if group == "impl_resolve":
            return load("coordinator/bin/lib/machine_local_impl_resolve.py", "g_impl").settings_home
        if group == "resolve_agent_klabauter":
            return load("coordinator/lib/resolve-agent-klabauter/_resolve_agent_klabauter.py", "g_agent_klabauter")._settings_home
        if group == "machine_local":
            return load("coordinator/templates/bin/_machine_local.py", "g_ml")._settings_home
        if group == "cli":
            mod = load("coordinator/bin/coordinator-settings-home.py", "g_cli")
            def run():
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = mod.main([])
                assert rc == 0, rc
                return buf.getvalue().strip()
            return run
        raise SystemExit("unknown group " + group)

    fn = make_fn()
    out = {}
    for state in %(states)r:
        base = scratch / state
        base.mkdir(parents=True)
        if state in ("new_only", "both", "stale_legacy_override"):
            (base / NEW).mkdir()
        if state in ("legacy_only", "both", "stale_legacy_override"):
            (base / LEGACY).mkdir()
        for var in ("COORDINATOR_SETTINGS_HOME", "CLAUDE_CONFIG_DIR"):
            os.environ.pop(var, None)
        os.environ["HOME"] = os.environ["USERPROFILE"] = str(base)
        os.environ["CLAUDE_HOME"] = str(base)
        if state == "stale_legacy_override":
            os.environ["COORDINATOR_SETTINGS_HOME"] = str(base / LEGACY) + os.sep
        elif state == "other_override":
            os.environ["COORDINATOR_SETTINGS_HOME"] = str(base / "elsewhere")
        out[state] = str(fn())
    print(json.dumps(out))
    '''
) % {"states": _STATES}

_GROUPS = (
    "engine",
    "lib",
    "claude_home",
    "impl_resolve",
    "resolve_agent_klabauter",
    "machine_local",
    "cli",
)


@pytest.mark.parametrize("group", _GROUPS)
def test_resolver_copy_agrees_with_the_interface_states(group, tmp_path):
    child = tmp_path / "child.py"
    child.write_text(_CHILD, encoding="utf-8")
    scratch = tmp_path / "homes"
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "SYSTEMROOT", "TMPDIR", "TEMP", "TMP")}
    done = subprocess.run(
        [sys.executable, str(child), str(REPO_ROOT), group, str(scratch)],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(tmp_path),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert done.returncode == 0, done.stderr
    got = json.loads(done.stdout.strip().splitlines()[-1])
    assert set(got) == set(_STATES)
    for state in _STATES:
        want = os.path.normcase(os.path.normpath(_expected(group, state, scratch / state)))
        have = os.path.normcase(os.path.normpath(got[state]))
        assert have == want, f"{group} / {state}: resolved {got[state]!r}, rule says {want!r}"
