"""
coordinator_core.plugin_health.tests.test_drift

Pytest port of coordinator-content-repo coordinator/bin/check-plugin-drift.test.sh — the Leg-3
working-tree-root regression net pinning fix d82ba601 + follow-up 9acb8ab9:
`git -C <live_path> status` on a data-only live path NESTED inside a parent git
repo (no nested .git, e.g. Example-retrieval-repo's ~/.claude/plugins/example-retrieval-repo) used to
escape UPWARD to the enclosing repo and report the parent's transient dirty tree
as the plugin's own — a perpetual false "[drift] working-tree ... refresh
blocked" on every active session. git_worktree_root_if_self() encapsulates the
guard (None -> Leg 3 skipped).

The original .test.sh sourced check-plugin-drift.sh via a CHECK_PLUGIN_DRIFT_
LIB_ONLY=1 sourcing hatch — that hatch cannot survive the port (there is no bash
file left to source). This module imports git_worktree_root_if_self() and
check_plugin() directly instead; every scenario (A-F) is preserved.

Adds two NEW regression cases the bash suite never exercised (both plan-directed
behavior deltas from the port, not ports of existing bash coverage):
  - test_mapping_check_rejects_malicious_finder: the eval() -> ast.literal_eval
    hardening in _venv_mapping_check — a finder file with `__import__('os')` in
    its MAPPING body must resolve to NO_FINDER, not execute.
  - test_default_leg_git_state_fetch_failure_warns: a failed `git fetch` now
    emits a [warn] stderr line (visible-but-non-blocking) instead of silently
    falling through to a stale-ref comparison, while still returning the
    stale-ref-derived verdict rather than crashing.

Spec backlink: coordinator-content-repo:pln-bash-to-naked-python-engine-mi-c09292 § T3a-g2
Port of: check-plugin-drift.test.sh (DoE 15f58741, 2026-07-16)
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.plugin_health.drift import (
    _check_copy_install,
    _venv_mapping_check,
    check_plugin,
    git_worktree_root_if_self,
)
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags, no_console_passthrough_kwargs

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]


def _mkrepo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    env = {
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    git_setup.run(["git", "-C", str(path), "init", "-q"], check=True, **no_console_passthrough_kwargs())
    (path / "seed.txt").write_text("seed\n")
    git_setup.run(["git", "-C", str(path), "add", "seed.txt"], check=True, **no_console_passthrough_kwargs())
    git_setup.run(["git", "-C", str(path), "commit", "-qm", "seed"], check=True, env={**_env_base(), **env}, **no_console_passthrough_kwargs())


def _env_base():
    import os

    return dict(os.environ)


def test_a_standalone_repo_root_returns_own_canon(tmp_path: Path):
    repo_a = tmp_path / "standalone"
    _mkrepo(repo_a)
    import os

    got = git_worktree_root_if_self(repo_a)
    want = Path(os.path.realpath(str(repo_a)))
    assert got == want


def test_b_regression_nested_data_only_dir_returns_none(tmp_path: Path):
    parent = tmp_path / "parent"
    _mkrepo(parent)
    nested = parent / "plugins" / "data-only-live"
    nested.mkdir(parents=True)
    (nested / "data.bin").write_text("payload\n")

    got = git_worktree_root_if_self(nested)
    assert got is None


def test_c_nonexistent_path_returns_none(tmp_path: Path):
    got = git_worktree_root_if_self(tmp_path / "does-not-exist")
    assert got is None


def test_d_plain_non_git_dir_returns_none(tmp_path: Path):
    plain = tmp_path / "plain"
    plain.mkdir()
    got = git_worktree_root_if_self(plain)
    assert got is None


def test_e_regression_dirty_parent_nested_data_only_live_path_no_false_positive(tmp_path: Path):
    parent = tmp_path / "parent"
    _mkrepo(parent)
    nested = parent / "plugins" / "data-only-live"
    nested.mkdir(parents=True)
    (nested / "data.bin").write_text("payload\n")
    with (parent / "seed.txt").open("a") as f:
        f.write("dirty\n")

    result = check_plugin(
        "testplug",
        str(parent),
        str(nested),
        "origin/main",
        "",
        "",
        "",
    )

    joined_lines = "\n".join(result.lines)
    assert "working-tree:" not in joined_lines or "refresh blocked" not in joined_lines
    joined_stderr = "\n".join(result.stderr_lines)
    assert "Leg 3 skipped — live_path is not its own work-tree root" in joined_stderr


def test_f_standalone_dirty_repo_still_flagged(tmp_path: Path):
    repo_f = tmp_path / "dirty-live"
    _mkrepo(repo_f)
    with (repo_f / "seed.txt").open("a") as f:
        f.write("change\n")

    result = check_plugin(
        "dirtyplug",
        str(repo_f),
        str(repo_f),
        "origin/main",
        "",
        "",
        "",
    )

    joined_lines = "\n".join(result.lines)
    assert "working-tree:" in joined_lines and "refresh blocked" in joined_lines
    assert result.ok is False


def test_mapping_check_rejects_malicious_finder(tmp_path: Path):
    """eval() -> ast.literal_eval hardening: a finder file whose MAPPING body
    contains a non-literal expression (here, an attempted code-exec payload)
    must resolve to NO_FINDER — never execute — where the old eval() would."""
    site_packages = tmp_path / "site-packages"
    site_packages.mkdir()
    finder = site_packages / "__editable___testpkg_finder.py"
    finder.write_text(
        "MAPPING = {'testpkg': __import__('os').getcwd()}\n"
    )

    result = _venv_mapping_check(site_packages, tmp_path)
    assert result == "NO_FINDER"


def test_default_leg_git_state_fetch_failure_warns(tmp_path: Path, monkeypatch):
    """A failed `git fetch` no longer silently swallows into an undifferentiated
    stale-ref success path — it emits a [warn] stderr line and CONTINUES with
    the stale-ref comparison rather than crashing."""
    from coordinator_core.plugin_health import drift as drift_mod

    live = tmp_path / "live"
    _mkrepo(live)

    class _FailFetch:
        returncode = 1
        stdout = ""
        stderr = "fatal: unable to access (offline)"

    original_run_git = drift_mod._run_git

    def _fake_run_git(args, cwd=None, timeout=60):
        if args and args[0] == "fetch":
            return _FailFetch()
        return original_run_git(args, cwd=cwd, timeout=timeout)

    monkeypatch.setattr(drift_mod, "_run_git", _fake_run_git)

    result = check_plugin(
        "offlineplug",
        "",
        str(live),
        "origin/main",
        "",
        "",
        "",
    )

    joined_stderr = "\n".join(result.stderr_lines)
    assert "git fetch failed (offline?)" in joined_stderr
    assert result is not None


def _registry(tmp_path: Path, monkeypatch, body: str) -> None:
    reg = tmp_path / "reg"
    reg.mkdir()
    (reg / "registry.toml").write_text(body, encoding="utf-8")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg))


def test_run_only_source_is_live_exits_zero(tmp_path: Path, monkeypatch):
    from coordinator_core.plugin_health import drift as drift_mod

    _registry(tmp_path, monkeypatch, '[plugin.mirrors.coordinator-claude]\npropagation_mode = "source_is_live"\n')
    out, _err, code = drift_mod._run("", False)
    assert code == 0
    assert any("n/a by design" in ln for ln in out)


def _mixed_registry(tmp_path: Path, monkeypatch) -> None:
    _registry(
        tmp_path,
        monkeypatch,
        '[plugin.mirrors.live-a]\npropagation_mode = "source_is_live"\n'
        '[plugin.mirrors.copy-a]\npropagation_mode = "copy_install"\n',
    )


def test_run_ok_and_git_propagation_and_na_lines_exit_zero(tmp_path: Path, monkeypatch):
    from coordinator_core.plugin_health import drift as drift_mod

    _mixed_registry(tmp_path, monkeypatch)
    monkeypatch.setattr(
        drift_mod,
        "_check_copy_install",
        lambda name, *a, **k: drift_mod.DriftResult(
            ok=True, lines=[f"[ok-via-git-propagation] {name}: copy_install -- content matches"]
        ),
    )
    out, _err, code = drift_mod._run("", False)
    assert code == 0
    assert any("n/a by design" in ln for ln in out)
    assert any(ln.startswith("[ok-via-git-propagation]") for ln in out)
    assert not any(ln.startswith("[drift]") for ln in out)


def test_run_drift_line_beside_na_line_exits_one(tmp_path: Path, monkeypatch):
    from coordinator_core.plugin_health import drift as drift_mod

    _mixed_registry(tmp_path, monkeypatch)
    monkeypatch.setattr(
        drift_mod,
        "_check_copy_install",
        lambda name, *a, **k: drift_mod.DriftResult(
            ok=False, lines=[f"[drift] {name}: content differs"]
        ),
    )
    out, _err, code = drift_mod._run("", False)
    assert code == 1
    assert any("n/a by design" in ln for ln in out)


def test_run_drift_exit_names_plugin_even_when_probe_gave_no_line(tmp_path: Path, monkeypatch):
    from coordinator_core.plugin_health import drift as drift_mod

    _registry(tmp_path, monkeypatch, '[plugin.mirrors.silentplug]\npropagation_mode = ""\n')
    monkeypatch.setattr(
        drift_mod, "check_plugin", lambda *a, **k: drift_mod.DriftResult(ok=False)
    )
    out, _err, code = drift_mod._run("", False)
    assert code == 1
    assert any("silentplug" in ln and ln.startswith("[drift]") for ln in out)


def test_copy_install_content_equivalence_batches_multi_file_hash_object(tmp_path: Path):
    source = tmp_path / "source"
    _mkrepo(source)
    plugin_dir = source / "plugin" / "demo"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "same.txt").write_text("unchanged\n")
    (plugin_dir / "changed_a.txt").write_text("source-a\n")
    (plugin_dir / "changed_b.txt").write_text("source-b\n")
    env = {
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    git_setup.run(["git", "-C", str(source), "add", "-A"], check=True, **no_console_passthrough_kwargs())
    git_setup.run(
        ["git", "-C", str(source), "commit", "-qm", "add plugin files"],
        check=True,
        env={**_env_base(), **env},
        **no_console_passthrough_kwargs(),
    )
    head = subprocess.run(
        ["git", "-C", str(source), "rev-parse", "HEAD"],
        check=True, capture_output=True, text=True,
        **no_console_creationflags(),
    ).stdout.strip()

    live = tmp_path / "live"
    live.mkdir()
    (live / "same.txt").write_text("unchanged\n")
    (live / "changed_a.txt").write_text("live-a-DIFFERENT\n")
    (live / "changed_b.txt").write_text("live-b-DIFFERENT\n")
    (live / "version.txt").write_text("0" * 40)

    result = _check_copy_install(
        "demo", str(source), str(live), "plugin/demo", False,
    )

    joined = "\n".join(result.lines)
    assert not result.ok
    assert "changed_a.txt" in joined
    assert "changed_b.txt" in joined
    assert "same.txt" not in joined
    assert head[:12] in joined


def test_copy_install_hashes_live_under_the_source_repos_filter_not_claude_homes(
    tmp_path: Path, monkeypatch
):
    # holo-79 witness: a CRLF file committed verbatim (no attributes, autocrlf off)
    # and copied byte-identical to live was reported drifted because the live hash
    # ran under ~/.claude, whose `* text=auto` normalised the CRLF away.
    CRLF_PROBE = b'_VERSION = "v3.0.0"' + bytes([13, 10])
    claude_home = tmp_path / "home" / ".claude"
    claude_home.mkdir(parents=True)
    git_setup.run(["git", "init", "-q", str(claude_home)], check=True, **no_console_passthrough_kwargs())
    (claude_home / ".gitattributes").write_text("* text=auto\n")
    monkeypatch.chdir(claude_home)

    source = tmp_path / "source"
    _mkrepo(source)
    git_setup.run(["git", "-C", str(source), "config", "core.autocrlf", "false"], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    plugin_dir = source / "plugin" / "demo"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "probe.py").write_bytes(CRLF_PROBE)
    git_setup.run(["git", "-C", str(source), "add", "--", "plugin/demo/probe.py"], check=True, **no_console_passthrough_kwargs())
    git_setup.run(
        ["git", "-C", str(source), "commit", "-qm", "crlf"],
        check=True,
        env={**_env_base(), "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
             "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"},
        **no_console_passthrough_kwargs(),
    )
    live = tmp_path / "live"
    live.mkdir()
    (live / "probe.py").write_bytes(CRLF_PROBE)
    (live / "version.txt").write_text("d" * 40)

    result = _check_copy_install("demo", str(source), str(live), "plugin/demo", False)

    assert result.ok, result.lines
    assert any("[ok-via-git-propagation]" in ln for ln in result.lines)
