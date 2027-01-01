"""
Co-located pytest for coordinator_core.ops.install_shell_init_guard_seam.
Covers: the guard's two lines are baked into the rc block as literals, with no
interpreter call; an older block is replaced where it stands and every other
byte is kept; a second run writes nothing; --check-only never mutates; and the
graceful skip when no guard script is resolvable.

Never touches a real rc file — every rc path in this suite is under
tmp_path, and REPO_PROJECT_MAKIMA is set explicitly per test so resolution
never falls through to the operator's real machine-local registry.

Converted 2026-08-16 (C7b): `resolve_agent_klabauter_clone`'s tier-2 rung now reads
the machine-local registry in-process (`machine_resolver.registry_get`).
The autouse `_isolate_env` fixture below additionally points
`MACHINE_LOCAL_REGISTRY_DIR` at an empty, scratch `tmp_path` subdirectory so
the one test that relies on tier-2 falling through
(`test_graceful_skip_when_agent_klabauter_not_resolvable`) cannot read the
operator's REAL registry either -- per
`state/lessons/2026-07-17-redirect-state-home-env-to-tmp-in-unit-t-*.yaml`.

Spec backlink: docs/plans/2026-09-30-shell-init-guard-inline-bake.md
"""

from __future__ import annotations

import os
import shutil
import stat
import sys
from pathlib import Path

import pytest

from coordinator_core.ops import install_shell_init_guard_seam as seam


_REAL_GUARD = Path(__file__).resolve().parents[2] / "bin" / "shell-init-guard.py"

_DEFAULT_ULIMIT = "ulimit -S -f 8388608"  # 8 GiB in 1 KiB blocks
_FAILGLOB = "if command -v shopt >/dev/null 2>&1; then shopt -s failglob; fi"


def _pre_bake_block(guard_src: str) -> str:
    """The block this installer wrote before the bake, byte for byte."""
    return (
        f"{seam.SENTINEL}\n"
        "# Graceful no-op if agent-klabauter absent or python3 missing: the -f check + eval's 2>/dev/null +\n"
        "# the emitter's own fail-open behavior combine to make this safe to source unconditionally.\n"
        "# -f, not -x: the guard is interpreter-invoked and ships 100644 like the rest of agent-klabauter's bin/.\n"
        f'_cc_fsize_guard="{guard_src}"\n'
        'if [ -f "$_cc_fsize_guard" ]; then eval "$(python3 "$_cc_fsize_guard" 2>/dev/null)"; fi\n'
        "unset _cc_fsize_guard\n"
        f"{seam.SENTINEL_END}"
    )


def _legacy_block(guard_src: str) -> str:
    """The pre-C6 block: `-x`, and no closing marker."""
    return (
        f"{seam.SENTINEL}\n"
        f'_cc_fsize_guard="{guard_src}"\n'
        'if [ -x "$_cc_fsize_guard" ]; then eval "$(python3 "$_cc_fsize_guard" 2>/dev/null)"; fi\n'
        "unset _cc_fsize_guard"
    )


def _code_lines(rc_path: Path) -> "list[str]":
    """The one guard block's executable lines."""
    text = rc_path.read_text(encoding="utf-8")
    assert text.count(seam.SENTINEL) == 1 and text.count(seam.SENTINEL_END) == 1
    block = text[text.index(seam.SENTINEL) : text.index(seam.SENTINEL_END)]
    return [line for line in block.splitlines() if not line.startswith("#")]


@pytest.fixture()
def agent_klabauter_clone(tmp_path: Path) -> Path:
    """A agent-klabauter checkout carrying the real shell-init-guard.py at the mode
    agent-klabauter's real `bin/` uses: 100644, no execute bit. Every happy-path test
    below therefore doubles as a regression against re-introducing an
    exec-bit gate (bug fix, 2026-08-22)."""
    clone = tmp_path / "agent-klabauter"
    (clone / "bin").mkdir(parents=True)
    guard = clone / "bin" / "shell-init-guard.py"
    shutil.copyfile(_REAL_GUARD, guard)
    guard.chmod(0o644)
    return clone


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch, tmp_path):
    """Never let resolution fall through to the real machine-local registry
    or the real $SHELL/$HOME — every test sets what it needs explicitly."""
    monkeypatch.delenv("REPO_PROJECT_MAKIMA", raising=False)
    monkeypatch.delenv("COORDINATOR_SHIM_RC", raising=False)
    monkeypatch.delenv("COORDINATOR_OVERRIDE_FSIZE_CAP", raising=False)
    # Status rows gain a "PowerShell NOT covered" suffix on native Windows
    # (nt without MSYSTEM); pin the Git Bash shape so the literal-row
    # assertions are host-independent. The suffix has its own test below.
    monkeypatch.setenv("MSYSTEM", "UCRT64")
    empty_registry = tmp_path / "ml-registry"
    empty_registry.mkdir(exist_ok=True)
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(empty_registry))
    monkeypatch.setattr(seam, "_running_engine_root", lambda: "")
    monkeypatch.delenv("COORDINATOR_DISABLE_MACHINE_MUTATION", raising=False)


# ---------------------------------------------------------------------------
# --check-only: report only, never mutate
# ---------------------------------------------------------------------------


def test_check_only_reports_would_install_and_does_not_mutate(
    capsys, monkeypatch, tmp_path, agent_klabauter_clone
):
    monkeypatch.setenv("REPO_PROJECT_MAKIMA", str(agent_klabauter_clone))
    rc_path = tmp_path / ".bashrc"
    rc_path.write_text("# pre-existing content\n")

    rc = seam.main(["--check-only", "--rc", str(rc_path)])

    # Sentinel absent -- a real run would install it, so check-only now
    # fails loud rather than reporting an always-green 0.
    assert rc == 1
    out = capsys.readouterr().out
    assert f"shell_init_guard: check failed: sentinel absent in {rc_path} (would install)" in out
    # No mutation whatsoever.
    assert rc_path.read_text() == "# pre-existing content\n"


def test_check_only_when_sentinel_already_present_reports_ready(
    capsys, monkeypatch, tmp_path, agent_klabauter_clone
):
    monkeypatch.setenv("REPO_PROJECT_MAKIMA", str(agent_klabauter_clone))
    rc_path = tmp_path / ".bashrc"
    rc_path.write_text(
        f"# pre-existing content\n\n{seam._render_block([_DEFAULT_ULIMIT, _FAILGLOB])}\n", newline="\n"
    )
    before = rc_path.read_text()

    rc = seam.main(["--check-only", "--rc", str(rc_path)])

    assert rc == 0
    assert f"shell_init_guard: ready (no-op) ({rc_path})" in capsys.readouterr().out
    assert rc_path.read_text() == before


# ---------------------------------------------------------------------------
# Live run: writes sentinel-guarded block, append-not-clobber, idempotent
# ---------------------------------------------------------------------------


def test_live_run_writes_sentinel_block_and_preserves_prior_content(
    capsys, monkeypatch, tmp_path, agent_klabauter_clone
):
    monkeypatch.setenv("REPO_PROJECT_MAKIMA", str(agent_klabauter_clone))
    rc_path = tmp_path / ".bashrc"
    rc_path.write_text("# pre-existing content\nexport FOO=bar\n")

    rc = seam.main(["--rc", str(rc_path)])

    assert rc == 0
    assert f"shell_init_guard: installed ({rc_path})" in capsys.readouterr().out

    contents = rc_path.read_text()
    # Prior content preserved verbatim (append, not clobber).
    assert contents.startswith("# pre-existing content\nexport FOO=bar\n")
    assert seam.SENTINEL in contents
    assert _code_lines(rc_path) == [_DEFAULT_ULIMIT, _FAILGLOB]
    for banned in ("python", "eval", "shell-init-guard.py", str(agent_klabauter_clone)):
        assert banned not in contents
    # END marker closes the block (chunk C6) -- present on every fresh
    # write, positioned after the BEGIN sentinel.
    assert seam.SENTINEL_END in contents
    assert contents.index(seam.SENTINEL) < contents.index(seam.SENTINEL_END)


@pytest.mark.parametrize("old_block", [_pre_bake_block, _legacy_block], ids=["pre-bake", "begin-only"])
@pytest.mark.parametrize("eol", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_older_block_is_replaced_where_it_stands(
    capsys, monkeypatch, tmp_path, agent_klabauter_clone, old_block, eol
):
    """Every byte outside the block survives, including CRLF and bytes that are not UTF-8."""
    monkeypatch.setenv("REPO_PROJECT_MAKIMA", str(agent_klabauter_clone))
    rc_path = tmp_path / ".bashrc"
    before = b"# caf" + b"\xe9" + f"{eol}export A=1{eol}{eol}{eol}".encode()
    after = f"{eol}{eol}export B=2{eol}unset _cc_other{eol}no newline at the end".encode()
    old = old_block("/elsewhere/bin/shell-init-guard.py").replace("\n", eol).encode()
    rc_path.write_bytes(before + old + after)

    assert seam.main(["--check-only", "--rc", str(rc_path)]) == 1
    assert "would update" in capsys.readouterr().out
    assert rc_path.read_bytes() == before + old + after

    assert seam.main(["--rc", str(rc_path)]) == 0
    assert f"shell_init_guard: updated ({rc_path})" in capsys.readouterr().out
    # A CRLF rc's closing `\r` belongs to the block's last line; the `\n` after it stays.
    kept_after = after.removeprefix(b"\r")
    block = seam._render_block([_DEFAULT_ULIMIT, _FAILGLOB]).encode()
    assert rc_path.read_bytes() == before + block + kept_after

    assert seam.main(["--check-only", "--rc", str(rc_path)]) == 0


def test_a_second_older_block_is_dropped(monkeypatch, tmp_path, agent_klabauter_clone):
    monkeypatch.setenv("REPO_PROJECT_MAKIMA", str(agent_klabauter_clone))
    rc_path = tmp_path / ".bashrc"
    rc_path.write_text(
        f"# a\n{_legacy_block('/one')}\n# b\n{_pre_bake_block('/two')}\n# c\n", newline="\n"
    )
    assert seam.main(["--rc", str(rc_path)]) == 0
    assert _code_lines(rc_path) == [_DEFAULT_ULIMIT, _FAILGLOB]
    text = rc_path.read_text()
    assert [line for line in text.splitlines() if line in ("# a", "# b", "# c")] == ["# a", "# b", "# c"]
    assert "python3" not in text


def test_block_with_no_close_is_reported_and_left_alone(capsys, monkeypatch, tmp_path, agent_klabauter_clone):
    """With no closing line the span is unknown, so a replace could eat the operator's lines."""
    monkeypatch.setenv("REPO_PROJECT_MAKIMA", str(agent_klabauter_clone))
    rc_path = tmp_path / ".bashrc"
    content = f"# a\n{seam.SENTINEL}\nexport KEEP=1\n"
    rc_path.write_text(content, newline="\n")
    assert seam.main(["--rc", str(rc_path)]) == 0
    assert "shell_init_guard: skipped (the existing block in" in capsys.readouterr().out
    assert seam.main(["--check-only", "--rc", str(rc_path)]) == 1
    assert rc_path.read_text() == content


@pytest.mark.parametrize(
    "cap, ulimit_line, noted",
    [("2", "ulimit -S -f 2097152", False), ("unlimited", "ulimit -S -f unlimited", False), ("lots", _DEFAULT_ULIMIT, True)],
)
def test_cap_override_is_baked_at_install_time(
    capsys, monkeypatch, tmp_path, agent_klabauter_clone, cap, ulimit_line, noted
):
    monkeypatch.setenv("REPO_PROJECT_MAKIMA", str(agent_klabauter_clone))
    rc_path = tmp_path / ".bashrc"
    assert seam.main(["--rc", str(rc_path)]) == 0
    capsys.readouterr()
    monkeypatch.setenv("COORDINATOR_OVERRIDE_FSIZE_CAP", cap)
    assert seam.main(["--rc", str(rc_path)]) == 0
    assert _code_lines(rc_path) == [ulimit_line, _FAILGLOB]
    assert ("ignored invalid" in capsys.readouterr().err) is noted


def test_guard_without_the_import_contract_fails_and_writes_nothing(
    capsys, monkeypatch, tmp_path, agent_klabauter_clone
):
    (agent_klabauter_clone / "bin" / "shell-init-guard.py").write_text("x = 1\n")
    monkeypatch.setenv("REPO_PROJECT_MAKIMA", str(agent_klabauter_clone))
    rc_path = tmp_path / ".bashrc"
    assert seam.main(["--rc", str(rc_path)]) == 1
    assert "shell_init_guard: failed (cannot load the guard lines from" in capsys.readouterr().out
    assert not rc_path.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink and mode bits")
def test_update_keeps_a_symlinked_rc_and_its_mode(monkeypatch, tmp_path, agent_klabauter_clone):
    monkeypatch.setenv("REPO_PROJECT_MAKIMA", str(agent_klabauter_clone))
    target = tmp_path / "dotfiles" / "bashrc"
    target.parent.mkdir()
    target.write_text(f"{_pre_bake_block('/old')}\n")
    target.chmod(0o640)
    rc_path = tmp_path / ".bashrc"
    rc_path.symlink_to(target)
    assert seam.main(["--rc", str(rc_path)]) == 0
    assert rc_path.is_symlink()
    assert _code_lines(target) == [_DEFAULT_ULIMIT, _FAILGLOB]
    assert stat.S_IMODE(target.stat().st_mode) == 0o640


def test_running_engine_outranks_the_registry(monkeypatch, tmp_path, agent_klabauter_clone):
    registered = tmp_path / "registered"
    registered.mkdir()
    monkeypatch.setattr(seam._machine_resolver, "registry_get", lambda key: str(registered))
    monkeypatch.setattr(seam, "_running_engine_root", lambda: str(agent_klabauter_clone))
    assert seam.resolve_agent_klabauter_clone() == str(agent_klabauter_clone)


def test_live_run_is_idempotent_on_second_invocation(
    capsys, monkeypatch, tmp_path, agent_klabauter_clone
):
    monkeypatch.setenv("REPO_PROJECT_MAKIMA", str(agent_klabauter_clone))
    rc_path = tmp_path / ".bashrc"
    rc_path.write_text("# pre-existing content\n")

    rc1 = seam.main(["--rc", str(rc_path)])
    assert rc1 == 0
    after_first = rc_path.read_text()
    assert after_first.count(seam.SENTINEL) == 1

    capsys.readouterr()  # drain first-run output

    rc2 = seam.main(["--rc", str(rc_path)])
    assert rc2 == 0
    assert f"shell_init_guard: ready (no-op) ({rc_path})" in capsys.readouterr().out

    after_second = rc_path.read_text()
    # No second append — byte-identical to after the first run.
    assert after_second == after_first
    assert after_second.count(seam.SENTINEL) == 1


# ---------------------------------------------------------------------------
# Graceful skip when no guard is resolvable
# ---------------------------------------------------------------------------


def test_graceful_skip_when_agent_klabauter_not_resolvable(capsys, tmp_path):
    """Condition 1 of 3 — the repo is not registered at all. The message must
    name registration, and must not be shared with the two conditions below
    (bug fix, 2026-08-22: all three printed "agent-klabauter not found")."""
    rc_path = tmp_path / ".bashrc"
    rc_path.write_text("# pre-existing content\n")

    rc = seam.main(["--rc", str(rc_path)])

    assert rc == 0
    out = capsys.readouterr().out
    assert (
        "shell_init_guard: skipped (agent-klabauter not registered — "
        "set REPO_PROJECT_MAKIMA or machine-local repos.agent_klabauter)"
    ) in out
    # No mutation — graceful no-op leaves the rc file untouched.
    assert rc_path.read_text() == "# pre-existing content\n"


def test_graceful_skip_when_guard_script_missing(capsys, monkeypatch, tmp_path):
    """Condition 2 of 3 — the repo IS registered and the guard file is not
    there. The message names the path it looked for; it must never claim the
    repo is missing, which sends the operator hunting for a repo that is
    present."""
    empty_clone = tmp_path / "agent-klabauter-empty"
    empty_clone.mkdir()
    monkeypatch.setenv("REPO_PROJECT_MAKIMA", str(empty_clone))
    rc_path = tmp_path / ".bashrc"
    rc_path.write_text("# pre-existing content\n")

    rc = seam.main(["--rc", str(rc_path)])

    assert rc == 0
    out = capsys.readouterr().out
    guard_src = str(empty_clone / "bin" / "shell-init-guard.py")
    assert f"shell_init_guard: skipped (guard script absent: {guard_src})" in out
    assert "not found" not in out
    assert rc_path.read_text() == "# pre-existing content\n"


def test_graceful_skip_when_guard_script_not_readable(capsys, monkeypatch, tmp_path):
    """Condition 3 of 3 — the guard file is present but `python3` could not
    read it. Readability, not the execute bit, is what decides whether the
    interpreter can run it; the message names that condition and no other."""
    clone = tmp_path / "agent-klabauter-unreadable"
    (clone / "bin").mkdir(parents=True)
    guard = clone / "bin" / "shell-init-guard.py"
    guard.write_text("#!/usr/bin/env python3\nprint('')\n")
    guard.chmod(0o644)
    monkeypatch.setenv("REPO_PROJECT_MAKIMA", str(clone))
    rc_path = tmp_path / ".bashrc"
    rc_path.write_text("# pre-existing content\n")

    # `chmod(0o000)` is a no-op for the owner on Windows and for root on
    # POSIX, so the unreadable state is stubbed at the seam the production
    # code queries rather than asked of the filesystem. The real_access
    # fallback keeps every other probe genuine.
    real_access = seam.os.access

    def _fake_access(path, mode):
        if mode == os.R_OK and os.fspath(path) == str(guard):
            return False
        return real_access(path, mode)

    monkeypatch.setattr(seam.os, "access", _fake_access)

    rc = seam.main(["--rc", str(rc_path)])

    assert rc == 0
    out = capsys.readouterr().out
    assert f"shell_init_guard: skipped (guard script unreadable: {guard})" in out
    assert "not found" not in out
    assert "absent" not in out
    assert rc_path.read_text() == "# pre-existing content\n"


def test_non_executable_guard_still_installs(capsys, monkeypatch, tmp_path, agent_klabauter_clone):
    """The exec bit is not a condition. Agent-klabauter's `bin/` is committed 100644
    and invoked through `python3 <path>`, and no mode bit survives a Windows
    checkout — gating on one skipped the install on every clone, under a
    message that named a missing repo (bug fix, 2026-08-22)."""
    guard = agent_klabauter_clone / "bin" / "shell-init-guard.py"
    # Precondition holds only where an execute bit exists to be absent from —
    # Windows' os.access(X_OK) reports true for any readable file regardless
    # of chmod, so there is no "non-executable" state to assert there. The
    # behavioral assertions below (installed, never "skipped") are what this
    # test actually guards, on every platform.
    if sys.platform != "win32":
        assert not os.access(guard, os.X_OK)
    monkeypatch.setenv("REPO_PROJECT_MAKIMA", str(agent_klabauter_clone))
    rc_path = tmp_path / ".bashrc"
    rc_path.write_text("# pre-existing content\n")

    rc = seam.main(["--rc", str(rc_path)])

    assert rc == 0
    out = capsys.readouterr().out
    assert f"shell_init_guard: installed ({rc_path})" in out
    assert "skipped" not in out
    assert seam.SENTINEL in rc_path.read_text()


def test_seam_never_consults_the_execute_bit(monkeypatch, tmp_path, agent_klabauter_clone):
    """Fails loudly if any future edit re-introduces an X_OK probe on the
    guard path, at either the install gate or anywhere else in `main()`."""
    monkeypatch.setenv("REPO_PROJECT_MAKIMA", str(agent_klabauter_clone))
    rc_path = tmp_path / ".bashrc"
    real_access = seam.os.access
    x_ok_probes = []

    def _recording_access(path, mode):
        if mode == os.X_OK:
            x_ok_probes.append(os.fspath(path))
        return real_access(path, mode)

    monkeypatch.setattr(seam.os, "access", _recording_access)

    assert seam.main(["--rc", str(rc_path)]) == 0
    assert x_ok_probes == []


def test_rc_created_fresh_when_absent(monkeypatch, tmp_path, agent_klabauter_clone):
    """rc_path doesn't exist yet — a genuinely fresh operator env."""
    monkeypatch.setenv("REPO_PROJECT_MAKIMA", str(agent_klabauter_clone))
    rc_path = tmp_path / "new-rc-file"
    assert not rc_path.exists()

    rc = seam.main(["--rc", str(rc_path)])

    assert rc == 0
    assert rc_path.exists()
    assert seam.SENTINEL in rc_path.read_text()


@pytest.mark.skipif(sys.platform != "win32", reason="suffix is native-Windows only")
def test_native_windows_status_row_discloses_powershell_gap(
    capsys, monkeypatch, tmp_path, agent_klabauter_clone
):
    monkeypatch.setenv("REPO_PROJECT_MAKIMA", str(agent_klabauter_clone))
    monkeypatch.delenv("MSYSTEM", raising=False)
    rc_path = tmp_path / ".bashrc"

    assert seam.main(["--rc", str(rc_path)]) == 0

    assert (
        f"shell_init_guard: installed ({rc_path} — POSIX shells only; "
        "PowerShell sessions are NOT covered)"
    ) in capsys.readouterr().out


def test_mutation_switch_refuses_the_rewrite_and_leaves_the_rc(capsys, monkeypatch, tmp_path, agent_klabauter_clone):
    monkeypatch.setenv("REPO_PROJECT_MAKIMA", str(agent_klabauter_clone))
    monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
    rc_path = tmp_path / ".bashrc"
    rc_path.write_text("# keep\n")
    assert seam.main(["--rc", str(rc_path)]) == 1
    assert rc_path.read_text() == "# keep\n"
