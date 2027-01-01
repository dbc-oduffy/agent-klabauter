from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from subprocess import CompletedProcess

sys.path.insert(0, str(Path(__file__).resolve().parent))

import git_hook_install as ghi  # noqa: E402
from git_hook_install import _append_block, _ml_get, _shim_body  # noqa: E402
from coordinator_core.testing import git_setup


def _make_tool_bindir(tmp_path: Path, tools: dict) -> str:
    bindir = tmp_path / "tool-bindir"
    bindir.mkdir(exist_ok=True)
    for name, real_path in tools.items():
        link = bindir / name
        if not link.exists():
            try:
                link.symlink_to(real_path)
            except OSError:
                # Windows without Developer Mode or admin refuses symlinks (WinError 1314). The
                # hook bodies under test resolve tools through `sh`'s PATH lookup, so a POSIX
                # forwarder script serves; a copied binary would lose its sibling DLLs.
                link.write_text(f'#!/bin/sh\nexec "{Path(real_path).as_posix()}" "$@"\n', encoding="utf-8", newline="\n")
                link.chmod(0o755)
    return str(bindir)


def _sh() -> str:
    """Absolute path to a POSIX `sh`, or skip the calling test.

    NEGATIVE SPEC: never the literal `/bin/sh`. Windows is first-class for this
    suite and has no such path -- git ships `sh` under its own usr/bin -- so a
    hard-coded invocation dies with WinError 2 before the emitted hook body
    under test is ever read, failing identically whatever the code under test
    does. The emitted bodies' own `#!/bin/sh` shebangs are unaffected: git
    resolves those through its bundled shell, and every call site here invokes
    the interpreter explicitly rather than relying on the shebang.
    """
    sh = shutil.which("sh")
    if not sh:
        import pytest

        pytest.skip("no POSIX sh resolvable on PATH in this environment")
    return sh


def _sh_path(name: str) -> str:
    result = subprocess.run([_sh(), "-c", f"command -v {name}"], capture_output=True, text=True)
    path = result.stdout.strip()
    if not path:
        import pytest

        pytest.skip(f"{name} not found on PATH in this environment")
    return path


def _no_python_path(tmp_path: Path) -> str:
    return _make_tool_bindir(tmp_path, {"sh": _sh()})


_UNRESOLVABLE_BAKED_PY = "/nonexistent/coordinator-test/python"


def _with_unresolvable_interpreter(body: str) -> str:
    """Point the baked `_PY=` rung at a path that cannot exist.

    Sanitizing PATH alone stopped being enough at 304a1bc30: `_shim_body` now
    bakes an ABSOLUTE `sys.executable` and only falls back to the `$PATH` walk
    when `[ -x "$_PY" ]` fails, so a body under a python-free PATH still finds
    the real interpreter and runs the hook for real. Both rungs have to miss
    for the WARNING branch these tests pin to be reachable at all -- this
    handles the baked one, `_no_python_path` handles the walk.
    """
    return re.sub(r'^(_PY=")[^"]*(")$', r"\1" + _UNRESOLVABLE_BAKED_PY + r"\2", body, flags=re.M)


def test_shim_body_missing_interpreter_message_present_in_source() -> None:
    body = _shim_body("/fake/coord/bin", "coordinator-auto-push", 'exec "$_PY" "$SCRIPT" "$@"')
    assert "no python3/python/py interpreter found on PATH" in body
    assert "commits are NOT being auto-pushed / annotated by this hook" in body
    assert 'exit 0; }' in body


def test_shim_body_missing_interpreter_blocks_loudly_at_runtime(tmp_path: Path) -> None:
    body = _shim_body("/fake/coord/bin", "coordinator-auto-push", 'exec "$_PY" "$SCRIPT" "$@"')
    hook = tmp_path / "post-commit"
    hook.write_text(_with_unresolvable_interpreter(body), encoding="utf-8")

    env = dict(os.environ)
    env["PATH"] = _no_python_path(tmp_path)
    result = subprocess.run([_sh(), str(hook)], capture_output=True, text=True, env=env)

    assert result.returncode == 0
    assert "WARNING" in result.stderr
    assert "no python3/python/py interpreter found on PATH" in result.stderr


def test_shim_body_missing_interpreter_and_missing_script_read_the_same_shape() -> None:
    body = _shim_body("/fake/coord/bin", "coordinator-auto-push", 'exec "$_PY" "$SCRIPT" "$@"')
    assert body.count("[coordinator] WARNING: hook installed but") == 2
    assert body.count("commits are NOT being auto-pushed / annotated by this hook") == 2


# ---------------------------------------------------------------------------
# _HOOK_GEN_STAMP <-> emitted body shape coupling (AC3, plan
# 2026-08-14-hook-currency-stops-resting-on-a-comment.md). A checksum over
# `_shim_body`'s output for a fixed input pins TODAY's shape — the whole
# point of this test is that it goes RED the moment `_shim_body` grows a new
# rung (or drops one, or reorders a line) without `_HOOK_GEN_STAMP` in
# git_hook_install.py being bumped alongside it. The failure message says
# what to do, not merely that a checksum moved: bump the stamp, then update
# _EXPECTED_BODY_SHAPE_CHECKSUM here to match.
#
# THE BAKED INTERPRETER PATH IS NORMALIZED OUT BEFORE HASHING (2026-08-25, gen
# 5). `_shim_body` now interpolates `py_probe_sh.baked_python_lines`, which
# embeds THIS machine's `sys.executable`. That literal is machine state, not
# body SHAPE: hashing it would make this test pass only on the box that last
# updated the constant and fail on every other one — including the fleet floor
# (a MacBook), where the path is not even the same shape. `_normalize_baked_py`
# replaces the assigned value with a fixed placeholder so the checksum still
# goes red for a new/dropped/reordered rung — the thing this test exists to
# catch — and stays green across machines. It deliberately does NOT elide the
# whole line: the `_PY="..."` assignment and its `[ -x ]` self-heal sibling are
# rungs, and losing either must still be caught.
# ---------------------------------------------------------------------------

_EXPECTED_BODY_SHAPE_CHECKSUM = "ed7139fcf5d1f5fc34867684163639bd703a125b7d5a2a5602a15c49aed32a78"

_BAKED_PY_PLACEHOLDER = "<BAKED-INTERPRETER>"


def _normalize_baked_py(body: str) -> str:
    """Blank the machine path and the publish-rewritten names so one checksum holds on every mirror."""
    body = re.sub(
        r'^(_PY=")[^"]*(")$',
        r"\1" + _BAKED_PY_PLACEHOLDER + r"\2",
        body,
        flags=re.M,
    )
    body = re.sub(r"(?<=/plugins/cache/)[^/]+(?=/coordinator/)", "<MARKETPLACE>", body)
    body = re.sub(r"(?<=machine-local )repos\.[a-z_]+", "repos.<ENGINE-REPO>", body)
    return re.sub(r"(?<=/)\.[a-z]+(?:-[a-z]+)*-root\b", ".<ROOT-POINTER>", body)


def test_hook_gen_stamp_bump_is_required_for_shape_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ghi, "_resolve_agent_klabauter_bin_sh", lambda bin_dir, script_name: None)
    monkeypatch.setattr(ghi, "_resolve_klabauter_bin_sh", lambda script_name: None)
    body = _shim_body("/fake/coord/bin", "coordinator-auto-push", 'exec "$_PY" "$SCRIPT" "$@"')
    checksum = hashlib.sha256(_normalize_baked_py(body).encode("utf-8")).hexdigest()
    assert checksum == _EXPECTED_BODY_SHAPE_CHECKSUM, (
        f"_shim_body's emitted body shape changed (new checksum {checksum}) without a "
        "matching bump of _HOOK_GEN_STAMP in coordinator/bin/lib/git_hook_install.py. "
        "Fix: bump _HOOK_GEN_STAMP there, then update _EXPECTED_BODY_SHAPE_CHECKSUM in "
        "this test (coordinator/bin/lib/test_git_hook_install.py) to the new checksum."
    )
    assert ghi._hook_gen_stamp_line() in body


def test_interpreter_rung_costs_no_unconditional_subshell() -> None:
    """The emitted hook must not spend a process resolving its interpreter.

    `prepare-commit-msg` and `post-commit` fire on every NON-ENGINE commit —
    the backstop path that survives both the staged-rollback gate's deletion
    and the engine-side commit collapse. Until 2026-08-25 both bodies opened
    with `_PY="$(_py_resolve)"`, a command substitution (a subshell, i.e. a
    process) wrapping a `$PATH` walk, paid unconditionally on every fire.
    `baked_python_lines` replaces it with an assignment plus an `[ -x ]` test.

    Asserted as a SPAWN COUNT, never a duration: the per-hook delta is about
    one scheduler quantum on this box, and DR-344 makes a process-time figure
    inside the quantum a non-result.

    The content-root pointer rung's own `$(cat ...)` is deliberately NOT counted — it
    sits behind `[ -f "$SCRIPT" ] ||` and never runs on a box whose earlier
    SCRIPT rungs resolve. Counting it would credit this fix with removing a
    process that was already conditional, and overstating a saving is the
    recurring defect on this surface.
    """
    for script_name, invoke in (
        ("coordinator-auto-push", 'exec "$_PY" "$SCRIPT" "$@"'),
        ("coordinator-prepare-commit-msg", 'exec "$_PY" "$SCRIPT" "$@"'),
    ):
        body = _shim_body("/fake/coord/bin", script_name, invoke)

        assert "_py_resolve() {" in body, (
            f"{script_name}: the $PATH-walk fallback was removed — a stale "
            "baked path would now silently disable this fail-open hook"
        )
        assert '[ -x "$_PY" ] || _PY="$(_py_resolve)"' in body, (
            f"{script_name}: the bake no longer falls back to the walk"
        )

        unconditional = [
            line
            for line in body.split("\n")
            if "$(" in line
            and not line.lstrip().startswith("[ -f")
            and "||" not in line.split("$(")[0]
        ]
        assert not unconditional, (
            f"{script_name}: the interpreter rung must cost no unconditional "
            f"subshell; found {unconditional}"
        )

        walk_uses = [line for line in body.split("\n") if "$(_py_resolve)" in line]
        assert len(walk_uses) == 1, f"{script_name}: expected one guarded walk use, got {walk_uses}"
        assert walk_uses[0].lstrip().startswith("[ -x "), (
            f"{script_name}: the walk is invoked unconditionally: {walk_uses[0]!r}"
        )


def test_append_block_missing_interpreter_message_present_in_source() -> None:
    block = _append_block(
        "/fake/coord/bin",
        "coordinator-auto-push",
        "coordinator auto-push (crash insurance)",
        '"$_PY" "$_T" "$@"',
    )
    assert "no python3/python/py interpreter found on PATH" in block
    assert "commits are NOT being auto-pushed / annotated by this hook" in block


def test_append_block_missing_interpreter_blocks_loudly_at_runtime(tmp_path: Path) -> None:
    block = _append_block(
        "/fake/coord/bin",
        "coordinator-auto-push",
        "coordinator auto-push (crash insurance)",
        '"$_PY" "$_T" "$@"',
    )
    hook = tmp_path / "post-commit"
    hook.write_text(
        _with_unresolvable_interpreter("#!/bin/sh\n" + block + " || true\n"),
        encoding="utf-8",
    )

    env = dict(os.environ)
    env["PATH"] = _no_python_path(tmp_path)
    env["COORDINATOR_SETTINGS_HOME"] = (tmp_path / "no-such-settings-home").as_posix()
    result = subprocess.run([_sh(), str(hook)], capture_output=True, text=True, env=env)

    assert result.returncode == 0
    assert "WARNING" in result.stderr
    assert "no python3/python/py interpreter found on PATH" in result.stderr


def test_append_block_missing_interpreter_and_missing_script_both_warn() -> None:
    block = _append_block(
        "/fake/coord/bin",
        "coordinator-auto-push",
        "coordinator auto-push (crash insurance)",
        '"$_PY" "$_T" "$@"',
    )
    assert block.count("[coordinator] WARNING: hook installed but") == 2


def _run_resolution_hook(tmp_path, body, *, settings_script: bool):
    coord_bin = tmp_path / "coord-bin"
    coord_bin.mkdir()
    (coord_bin / "tool").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    settings_home = tmp_path / "settings-home"
    if settings_script:
        (settings_home / "bin").mkdir(parents=True)
        (settings_home / "bin" / "tool").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    hook = tmp_path / "hook"
    hook.write_text(body, encoding="utf-8")
    env = dict(os.environ)
    env["COORDINATOR_SETTINGS_HOME"] = settings_home.as_posix()
    env["HOME"] = (tmp_path / "home").as_posix()
    return coord_bin, subprocess.run([_sh(), str(hook)], capture_output=True, text=True, env=env)


def test_shim_body_notices_when_a_fallback_candidate_wins(tmp_path: Path) -> None:
    coord_bin = tmp_path / "coord-bin"
    body = _shim_body(coord_bin.as_posix(), "tool", "echo ran")
    _, result = _run_resolution_hook(tmp_path, body, settings_script=False)
    assert "ran" in result.stdout
    assert result.stderr.count("tool hook resolved via fallback") == 1
    assert (coord_bin / "tool").as_posix() in result.stderr


def test_shim_body_is_silent_when_the_settings_home_candidate_wins(tmp_path: Path) -> None:
    body = _shim_body((tmp_path / "coord-bin").as_posix(), "tool", "echo ran")
    _, result = _run_resolution_hook(tmp_path, body, settings_script=True)
    assert "ran" in result.stdout
    assert "resolved via fallback" not in result.stderr


def test_append_block_notices_when_a_fallback_candidate_wins(tmp_path: Path) -> None:
    coord_bin = tmp_path / "coord-bin"
    block = _append_block(coord_bin.as_posix(), "tool", "coordinator tool", "echo ran")
    _, result = _run_resolution_hook(tmp_path, "#!/bin/sh\n" + block + "\n", settings_script=False)
    assert "ran" in result.stdout
    assert result.stderr.count("tool hook resolved via fallback") == 1


def test_append_block_is_silent_when_the_settings_home_candidate_wins(tmp_path: Path) -> None:
    block = _append_block((tmp_path / "coord-bin").as_posix(), "tool", "coordinator tool", "echo ran")
    _, result = _run_resolution_hook(tmp_path, "#!/bin/sh\n" + block + "\n", settings_script=True)
    assert "ran" in result.stdout
    assert "resolved via fallback" not in result.stderr


import pytest

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]


@pytest.mark.skipif(os.name != "nt", reason="WinError 193 exec defect is Windows-only")
def test_ml_get_resolves_via_cmd_twin_on_windows(tmp_path: Path) -> None:
    ml_bin = tmp_path / "machine-local"
    ml_bin.write_text("#!/usr/bin/env python3\nraise SystemExit(1)\n", encoding="utf-8")
    ml_cmd = tmp_path / "machine-local.cmd"
    ml_cmd.write_text(
        "@echo off\r\n"
        'if "%1"=="get" if "%2"=="repos.agent_klabauter" (echo dummy-resolved-value) else (exit /b 1)\r\n',
        encoding="utf-8",
    )

    result = _ml_get(str(ml_bin), "repos.agent_klabauter")

    assert result == "dummy-resolved-value"


def test_ml_get_exec_failure_warns_to_stderr_and_returns_none(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    unlaunchable = tmp_path

    result = _ml_get(str(unlaunchable), "some.key")

    assert result is None
    captured = capsys.readouterr()
    assert "could not execute machine-local resolver" in captured.err


def test_container_registry_keys_are_not_heal_targets(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fleet_root = tmp_path / "fleet"
    (fleet_root / "agent-klabauter").mkdir(parents=True)
    monkeypatch.setattr(
        ghi,
        "_merged_flat_registry",
        lambda: {
            "repos.fleet_root": str(fleet_root),
            "repos.agent_klabauter": str(fleet_root / "agent-klabauter"),
        },
    )

    roots = ghi._registry_repo_roots("")

    assert [key for key, _ in roots] == ["repos.agent_klabauter"]
    assert ghi._classify_target(str(fleet_root)) == "missing", (
        "guards the premise: fleet_root is excluded because it WOULD warn, "
        "not because it happens to classify cleanly"
    )


def _make_worktree(tmp_path: Path, name: str = "wt") -> Path:
    import pytest

    git = shutil.which("git")
    if not git:
        pytest.skip("no git resolvable on PATH in this environment")
    main_repo = tmp_path / "main"
    main_repo.mkdir()
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    git_setup.run([git, "init", "-q", str(main_repo)], check=True, env=env, creationflags=no_window)
    (main_repo / "f.txt").write_text("x", encoding="utf-8")
    git_setup.run([git, "-C", str(main_repo), "add", "f.txt"], check=True, env=env, creationflags=no_window)
    git_setup.run(
        [git, "-C", str(main_repo), "commit", "-q", "-m", "init"], check=True, env=env, creationflags=no_window
    )
    wt_root = tmp_path / name
    subprocess.run(
        [git, "-C", str(main_repo), "worktree", "add", str(wt_root), "-b", name],
        check=True,
        env=env,
        creationflags=no_window,
    )
    return wt_root


def test_resolve_git_hooks_dir_follows_worktree_gitfile_indirection(tmp_path: Path) -> None:
    wt_root = _make_worktree(tmp_path)

    resolved = ghi._resolve_git_hooks_dir(str(wt_root))

    assert resolved is not None
    assert os.path.isdir(resolved), f"resolved git dir does not exist: {resolved}"
    assert os.path.normcase(os.path.normpath(resolved)) == os.path.normcase(
        os.path.normpath(str(tmp_path / "main" / ".git"))
    )


def test_classify_target_admits_a_worktree_checkout(tmp_path: Path) -> None:
    wt_root = _make_worktree(tmp_path)
    (wt_root / "CLAUDE.md").write_text("x", encoding="utf-8")

    assert ghi._classify_target(str(wt_root)) == "worktree"


def test_ensure_hook_installs_into_worktree_common_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wt_root = _make_worktree(tmp_path)
    coord_bin = tmp_path / "bin"
    coord_bin.mkdir()
    (coord_bin / "coordinator-prepare-commit-msg").write_text("x", encoding="utf-8")
    monkeypatch.setattr(ghi, "_resolve_coord_bin", lambda bin_dir, name: str(coord_bin))

    rc = ghi.ensure_prepare_commit_msg_hook(str(coord_bin), root=str(wt_root))

    assert rc == 0
    installed = tmp_path / "main" / ".git" / "hooks" / "prepare-commit-msg"
    assert installed.is_file(), "hook was not written into the common gitdir"
    never_written = wt_root / ".git" / "hooks" / "prepare-commit-msg"
    assert not never_written.exists(), (
        "'.git' is a FILE for a worktree, not a directory — this path can "
        "never legitimately exist"
    )


def test_ensure_hooks_fleet_one_bad_repo_does_not_abort_the_rest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    good_root = tmp_path / "zzz-good"
    good_root.mkdir()
    (good_root / ".git").mkdir()
    (good_root / "CLAUDE.md").write_text("x", encoding="utf-8")

    monkeypatch.setattr(
        ghi,
        "_registry_repo_roots",
        lambda bin_dir: [
            ("repos.aaa_bad", "/definitely/not/a/real/path"),
            ("repos.zzz_good", str(good_root)),
        ],
    )
    monkeypatch.setattr(ghi, "_classify_target", lambda root: (
        "worktree" if root == str(good_root) else "worktree"
    ))

    def _fake_ensure(bin_dir, root=None, outcome=None, check_only: bool = False) -> int:
        if root == "/definitely/not/a/real/path":
            raise OSError("simulated: unreadable .git")
        if outcome is not None:
            outcome.append("installed-absent")
        return 0

    monkeypatch.setattr(ghi, "ensure_prepare_commit_msg_hook", _fake_ensure)

    rc = ghi.ensure_hooks_fleet(str(tmp_path))

    assert rc == 0
    captured = capsys.readouterr()
    assert "repos.zzz_good prepare-commit-msg: installed-absent" in captured.err, (
        "the good repo sorted AFTER the bad one must still be healed"
    )
    assert "unexpected error" in captured.err
    assert "repos.aaa_bad" in captured.err


def test_ensure_hooks_fleet_default_never_fails_even_when_owned_hook_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    owned_root = tmp_path / "owned"
    owned_root.mkdir()
    (owned_root / ".git").mkdir()
    (owned_root / "CLAUDE.md").write_text("x", encoding="utf-8")

    monkeypatch.setattr(
        ghi, "_registry_repo_roots", lambda bin_dir: [("repos.owned", str(owned_root))]
    )
    monkeypatch.setattr(ghi, "_classify_target", lambda root: "worktree")

    def _fake_ensure_no_write(bin_dir, root=None, outcome=None, check_only: bool = False) -> int:
        if outcome is not None:
            outcome.append("installed-absent")
        return 0

    monkeypatch.setattr(ghi, "ensure_prepare_commit_msg_hook", _fake_ensure_no_write)

    rc = ghi.ensure_hooks_fleet(str(tmp_path))

    assert rc == 0
    assert not (owned_root / ".git" / "hooks" / "prepare-commit-msg").exists()


def test_ensure_hooks_fleet_strict_fails_when_owned_hook_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    owned_root = tmp_path / "owned"
    owned_root.mkdir()
    (owned_root / ".git").mkdir()
    (owned_root / "CLAUDE.md").write_text("x", encoding="utf-8")

    monkeypatch.setattr(
        ghi, "_registry_repo_roots", lambda bin_dir: [("repos.owned", str(owned_root))]
    )
    monkeypatch.setattr(ghi, "_classify_target", lambda root: "worktree")

    def _fake_ensure_no_write(bin_dir, root=None, outcome=None, check_only: bool = False) -> int:
        if outcome is not None:
            outcome.append("installed-absent")
        return 0

    monkeypatch.setattr(ghi, "ensure_prepare_commit_msg_hook", _fake_ensure_no_write)

    rc = ghi.ensure_hooks_fleet(str(tmp_path), strict=True)

    assert rc == 1
    captured = capsys.readouterr()
    assert "repos.owned" in captured.err
    assert "not present/executable after install" in captured.err


def test_ensure_hooks_fleet_strict_stays_clean_when_hook_actually_lands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    owned_root = tmp_path / "owned"
    owned_root.mkdir()
    (owned_root / ".git" / "hooks").mkdir(parents=True)
    (owned_root / "CLAUDE.md").write_text("x", encoding="utf-8")
    hook_path = owned_root / ".git" / "hooks" / "prepare-commit-msg"
    hook_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    hook_path.chmod(0o755)

    monkeypatch.setattr(
        ghi, "_registry_repo_roots", lambda bin_dir: [("repos.owned", str(owned_root))]
    )
    monkeypatch.setattr(ghi, "_classify_target", lambda root: "worktree")

    def _fake_ensure_real_write(bin_dir, root=None, outcome=None, check_only: bool = False) -> int:
        if outcome is not None:
            outcome.append("already-current")
        return 0

    monkeypatch.setattr(ghi, "ensure_prepare_commit_msg_hook", _fake_ensure_real_write)

    rc = ghi.ensure_hooks_fleet(str(tmp_path), strict=True)

    assert rc == 0


def test_ensure_hooks_fleet_strict_ignores_mirror_absence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mirror_root = tmp_path / "mirror"
    mirror_root.mkdir()
    (mirror_root / ".git").mkdir()

    monkeypatch.setattr(
        ghi, "_registry_repo_roots", lambda bin_dir: [("repos.mirror", str(mirror_root))]
    )

    rc = ghi.ensure_hooks_fleet(str(tmp_path), strict=True)

    assert rc == 0


_RETIRED_BODY = "#!/bin/sh\nexec retired-thing\n"


def _disposition_fleet(tmp_path, monkeypatch, kind):
    from coordinator_core.git import hook_dispositions as hd

    root = tmp_path / "clone"
    (root / ".git" / "hooks").mkdir(parents=True)
    hook = root / ".git" / "hooks" / "post-commit"
    hook.write_bytes(_RETIRED_BODY.encode("utf-8"))
    entry = hd.HookDisposition(
        id="synthetic-retired",
        hook_name="post-commit",
        action="remove",
        identify=lambda t: hd.Match(0, len(t)) if t == _RETIRED_BODY else None,
    )
    monkeypatch.setattr(hd, "DISPOSITIONS", (entry,), raising=False)
    monkeypatch.setattr(ghi, "_registry_repo_roots", lambda bin_dir: [("repos.clone", str(root))])
    monkeypatch.setattr(ghi, "_classify_target", lambda r: kind)
    monkeypatch.setattr(ghi, "_unregistered_hooked_repos", lambda registered: [])
    return hook


def test_fleet_check_only_reports_stale_and_does_not_touch_the_hook(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    hook = _disposition_fleet(tmp_path, monkeypatch, "mirror")

    rc = ghi.ensure_hooks_fleet(str(tmp_path), check_only=True)

    assert rc == 0
    assert hook.read_text(encoding="utf-8") == _RETIRED_BODY
    assert not (hook.parent / "post-commit.retired").exists()
    err = capsys.readouterr().err
    assert "coordinator-hook-disposition: stale repos.clone post-commit synthetic-retired" in err


def test_fleet_repair_removes_with_backup_on_a_mirror_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    hook = _disposition_fleet(tmp_path, monkeypatch, "mirror")

    rc = ghi.ensure_hooks_fleet(str(tmp_path))

    assert rc == 0
    assert not hook.exists()
    assert (hook.parent / "post-commit.retired").read_text(encoding="utf-8") == _RETIRED_BODY
    assert "repos.clone post-commit: removed (synthetic-retired)" in capsys.readouterr().err


def test_fleet_repair_reports_busy_in_the_errored_style(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    hook = _disposition_fleet(tmp_path, monkeypatch, "mirror")
    from coordinator_core.git import hook_dispositions as hd

    monkeypatch.setattr(hd, "_act", lambda *a, **k: "busy")

    rc = ghi.ensure_hooks_fleet(str(tmp_path))

    assert rc == 0
    assert hook.exists()
    assert "repos.clone post-commit: busy (synthetic-retired)" in capsys.readouterr().err


def test_fleet_skips_disposition_for_missing_targets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    hook = _disposition_fleet(tmp_path, monkeypatch, "missing")

    rc = ghi.ensure_hooks_fleet(str(tmp_path))

    assert rc == 0
    assert hook.exists()


def test_no_commit_path_caller_reaches_the_repairing_disposition_walk() -> None:
    """Only `ensure_hooks_fleet` (via `_apply_dispositions`) may call
    `apply_repo`; the per-repo installers and commit-path callers may not."""
    import ast

    lib = Path(ghi.__file__).resolve()
    tree = ast.parse(lib.read_text(encoding="utf-8"))
    callers: dict = {}
    for fn in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
        for node in ast.walk(fn):
            if isinstance(node, ast.Call):
                f = node.func
                name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
                if name in ("apply_repo", "_apply_dispositions"):
                    callers.setdefault(name, set()).add(fn.name)
    assert callers.get("apply_repo") == {"_apply_dispositions"}
    assert callers.get("_apply_dispositions") == {"ensure_hooks_fleet"}

    bin_dir = lib.parent.parent
    for name in ("coordinator-ensure-prepare-commit-msg-hook.py",):
        if (bin_dir / name).is_file():
            text = (bin_dir / name).read_text(encoding="utf-8")
            assert "apply_repo" not in text and "ensure_hooks_fleet" not in text, name

    root = bin_dir.parent.parent
    for rel in ("coordinator_core/ops/ceremony/git_native.py", "coordinator_core/install/substrate.py"):
        p = root / rel
        if p.is_file():
            text = p.read_text(encoding="utf-8")
            assert "apply_repo(" not in text and "ensure_hooks_fleet(" not in text, rel


# ---------------------------------------------------------------------------
# The no-session gate is GENERATED from the ladder, never hand-copied.
# ---------------------------------------------------------------------------

def test_session_gate_is_generated_from_the_ladder() -> None:
    """The emitted no-session gate must name exactly SESSION_ENV_PRECEDENCE.

    This is the artifact that makes `skip_if_all_unset` safe to exist. The
    danger it guards is NOT divergence at authoring time -- the caller passes
    the constant, so the emitted line cannot disagree the day it is written.
    It is STALENESS: the ladder gains or loses a tier later, and an installed
    hook keeps testing the old set. That drift is silent and fails in the worst
    direction (a commit that should be stamped exits early with no Session-Id),
    which is exactly why a third hand-written copy of this ladder was refused.

    A gen-stamp bump does not cover it: forgetting the bump and forgetting the
    gate are the same forgetting. This test fails on the ladder change itself,
    before anything is installed anywhere.
    """
    from coordinator_core.session.core import SESSION_ENV_PRECEDENCE

    body = _shim_body(
        "/fake/coord/bin",
        "coordinator-prepare-commit-msg",
        'exec "$_PY" "$SCRIPT" "$@"',
        skip_if_all_unset=SESSION_ENV_PRECEDENCE,
    )
    gate = [ln for ln in body.splitlines() if ln.startswith('[ -z "')]
    assert len(gate) == 1, f"expected exactly one no-session gate, got {gate}"
    expected = '[ -z "' + "".join(f"${v}" for v in SESSION_ENV_PRECEDENCE) + '" ] && {'
    assert gate[0].startswith(expected), (
        f"the emitted no-session gate {gate[0]!r} no longer matches "
        f"SESSION_ENV_PRECEDENCE {tuple(SESSION_ENV_PRECEDENCE)!r}. The ladder moved. "
        "Fix: nothing in this test -- re-emit the hooks (the gate is generated), bump "
        "_HOOK_GEN_STAMP, and reinstall, or installed hooks keep testing the old tier set."
    )


def test_session_gate_resolves_before_any_interpreter_resolution() -> None:
    from coordinator_core.session.core import SESSION_ENV_PRECEDENCE

    body = _shim_body(
        "/fake/coord/bin",
        "coordinator-prepare-commit-msg",
        'exec "$_PY" "$SCRIPT" "$@"',
        skip_env="COORDINATOR_TRAILERS_ALREADY_APPLIED",
        skip_if_all_unset=SESSION_ENV_PRECEDENCE,
    )
    lines = body.splitlines()
    gate_at = max(i for i, ln in enumerate(lines) if ln.startswith("[ -n \"$COORDINATOR_TRAILERS") or ln.startswith('[ -z "'))
    first_interp = min(
        i for i, ln in enumerate(lines) if ln.startswith("_py_resolve()") or ln.startswith('_PY=')
    )
    assert gate_at < first_interp, (
        f"a guard at line {gate_at + 1} sits at or below the first interpreter rung at "
        f"line {first_interp + 1} -- the ordering invariant is broken"
    )


def test_post_commit_never_carries_the_no_session_gate() -> None:
    """auto-push is the SOLE PUBLISHER on a non-engine commit.

    A no-session commit is precisely when nothing else will push it, so gating
    post-commit on session presence would silently stop pushing the commits most
    in need of it -- fail-closed on publication, wearing the costume of an
    optimisation. Negative spec, pinned: only prepare-commit-msg may carry it.
    """
    body = _shim_body(
        "/fake/coord/bin",
        "coordinator-auto-push",
        'exec "$_PY" "$SCRIPT" "$@"',
        skip_env="COORDINATOR_AUTO_PUSH_SUPPRESS_FOR_SYNC_PUSH",
    )
    assert not [ln for ln in body.splitlines() if ln.startswith('[ -z "')]
    assert "CLAUDE_SESSION_ID" not in body


_APPEND_BLOCK_ARGS = (
    "/fake/coord/bin",
    "coordinator-prepare-commit-msg",
    "coordinator Session-Id trailer injection",
    '"$_PY" "$_T" "$@"',
)


def test_append_block_defines_every_helper_it_calls() -> None:
    block = _append_block(*_APPEND_BLOCK_ARGS)
    assert "_have_py " in block, "no _have_py call at all — the rungs regressed to [ -f ]"
    assert '_have_py() {' in block, (
        "_append_block calls _have_py without emitting its definition. The block is "
        "appended into a foreign hook, so nothing above it is ours to borrow from."
    )
    assert block.index('_have_py() {') < block.index('_have_py "')


def test_append_block_resolution_rungs_never_use_bare_dash_f() -> None:
    block = _append_block(*_APPEND_BLOCK_ARGS)
    assert '[ -f "$_T" ]' not in block
    assert '[ ! -f "$_T" ]' not in block


def test_append_block_runs_an_installed_exe_forwarder_directly(tmp_path: Path) -> None:
    settings_home = tmp_path / "settings-home"
    (settings_home / "bin").mkdir(parents=True)
    forwarder = settings_home / "bin" / "coordinator-prepare-commit-msg.exe"
    marker = tmp_path / "forwarder-ran"
    forwarder.write_text(
        f'#!/bin/sh\nprintf ran > "{marker.as_posix()}"\n', encoding="utf-8"
    )
    forwarder.chmod(0o755)

    hook = tmp_path / "prepare-commit-msg"
    hook.write_text(
        _with_unresolvable_interpreter(
            "#!/bin/sh\n" + _append_block(*_APPEND_BLOCK_ARGS) + " || true\n"
        ),
        encoding="utf-8",
    )

    env = dict(os.environ)
    env["COORDINATOR_SETTINGS_HOME"] = settings_home.as_posix()
    result = subprocess.run([_sh(), str(hook)], capture_output=True, text=True, env=env)

    assert result.returncode == 0
    assert marker.exists(), (
        f"the .exe forwarder was not run; stderr={result.stderr!r}"
    )
    assert "WARNING" not in result.stderr


def test_append_block_emits_no_shell_errors_when_nothing_resolves(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ghi, "_resolve_agent_klabauter_bin_sh", lambda bin_dir, script_name: None)
    monkeypatch.setattr(ghi, "_resolve_klabauter_bin_sh", lambda script_name: None)
    hook = tmp_path / "post-commit"
    hook.write_text(
        _with_unresolvable_interpreter(
            "#!/bin/sh\n" + _append_block(*_APPEND_BLOCK_ARGS) + " || true\n"
        ),
        encoding="utf-8",
    )

    env = dict(os.environ)
    env["PATH"] = _no_python_path(tmp_path)
    env["COORDINATOR_SETTINGS_HOME"] = (tmp_path / "no-such-settings-home").as_posix()
    # The block's last fallback is the Claude plugin cache under $HOME; a box with Claude
    # installed would resolve a script there and never reach "not found".
    env["HOME"] = env["USERPROFILE"] = (tmp_path / "no-such-home").as_posix()
    result = subprocess.run([_sh(), str(hook)], capture_output=True, text=True, env=env)

    assert result.returncode == 0
    assert "not found" in result.stderr
    for line in result.stderr.splitlines():
        assert "[coordinator] WARNING" in line, f"unexpected shell error: {line!r}"


def test_both_hook_emitters_normalise_msys_drive_letters() -> None:
    shim = _shim_body("/fake/coord/bin", "coordinator-prepare-commit-msg", "hdr")
    append = _append_block(*_APPEND_BLOCK_ARGS)

    for label, body, var in (
        ("_shim_body", shim, "SCRIPT"),
        ("_append_block", append, "_T"),
    ):
        assert f'case "${var}" in /?/*)' in body, (
            f"{label} does not normalise the MSYS drive-letter form on ${var}. "
            "Under git's MSYS sh a /c/Users/... path passes every existence "
            "test and then execs against a native python.exe that has no /c "
            "mount. Both emitters carry this expansion or neither is correct "
            "-- see their own docstrings."
        )


def test_append_block_msys_normalisation_actually_transforms_the_path() -> None:
    sh = _sh()
    if not sh:
        import pytest

        pytest.skip("no POSIX sh available on this host")

    append = _append_block(*_APPEND_BLOCK_ARGS)
    match = re.search(r'case "\$_T" in /\?/\*\).*?esac', append, re.S)
    assert match, "the normalisation fragment is not in _append_block's output"

    script = f'_T="/c/Users/someone/bin/tool"\n{match.group(0)}\nprintf %s "$_T"\n'
    result = subprocess.run([sh, "-c", script], capture_output=True, text=True)

    assert result.returncode == 0, result.stderr
    # A LOWERCASE drive letter, and that is correct. The expansion is pure
    # parameter substitution -- it relocates the drive letter, it does not
    # upcase it, and Windows drive letters are case-insensitive so either case
    # resolves identically for the native python.exe this exists to feed.
    # Asserted explicitly because BOTH emitters' comments spell the converted
    # form with an UPPERCASE drive letter (corrected 2026-08-31): a reader who
    assert result.stdout == "c:" + "/Users/someone/bin/tool", (
        f"expansion produced {result.stdout!r}, not the relocated drive form"
    )


def test_append_block_msys_normalisation_leaves_a_windows_path_alone() -> None:
    sh = _sh()
    if not sh:
        import pytest

        pytest.skip("no POSIX sh available on this host")

    append = _append_block(*_APPEND_BLOCK_ARGS)
    match = re.search(r'case "\$_T" in /\?/\*\).*?esac', append, re.S)
    assert match

    script = f'_T="{"C:" + "/Users/someone/bin/tool"}"\n{match.group(0)}\nprintf %s "$_T"\n'
    result = subprocess.run([sh, "-c", script], capture_output=True, text=True)

    assert result.returncode == 0, result.stderr
    assert result.stdout == "C:" + "/Users/someone/bin/tool"


def test_shim_body_execs_a_posix_native_forwarder_instead_of_the_interpreter() -> None:
    body = _shim_body(
        "/fake/coord/bin",
        "coordinator-prepare-commit-msg",
        'exec "$_PY" "$SCRIPT" "$@"',
    )
    assert "_native() {" in body, "no native-image probe at all — gen 12 regressed"
    assert body.index("_native() {") < body.index('_native "$_fwd"')
    assert body.index('_native "$_fwd" && exec') < body.index('SCRIPT=')


def test_append_block_defines_the_native_probe_it_calls() -> None:
    block = _append_block(*_APPEND_BLOCK_ARGS)
    assert "_native() {" in block, (
        "_append_block calls _native without emitting its definition. The block "
        "is appended into a foreign hook, so nothing above it is ours to borrow."
    )
    assert block.index("_native() {") < block.index('_native "')


def test_native_probe_costs_no_subprocess() -> None:
    body = _shim_body(
        "/fake/coord/bin",
        "coordinator-prepare-commit-msg",
        'exec "$_PY" "$SCRIPT" "$@"',
    )
    probe = re.search(r"_native\(\) \{.*?\}\n", body, re.S)
    assert probe
    for spawner in ("$(", "`", "file ", "head ", "od ", "xxd ", "grep "):
        assert spawner not in probe.group(0), f"native probe spawns via {spawner!r}"


def test_native_probe_leaves_a_genuine_python_script_to_the_interpreter(tmp_path: Path) -> None:
    sh = _sh()
    if not sh:
        import pytest

        pytest.skip("no POSIX sh available on this host")

    body = _shim_body(
        "/fake/coord/bin",
        "coordinator-prepare-commit-msg",
        'exec "$_PY" "$SCRIPT" "$@"',
    )
    probe = re.search(r"_native\(\) \{.*?\}\n", body, re.S).group(0)

    script = tmp_path / "cli"
    script.write_text("#!/usr/bin/env python3\nprint(1)\n", encoding="utf-8")
    script.chmod(0o755)
    checks = f'{probe}_native "{script.as_posix()}" && printf native || printf script\n'
    result = subprocess.run([sh, "-c", checks], capture_output=True, text=True)

    assert result.returncode == 0, result.stderr
    assert result.stdout == "script"


def test_native_probe_misclassifies_an_executable_shebangless_non_native_file(tmp_path: Path) -> None:
    """PINS THE ACCEPTED RESIDUAL (code-review finding, 2026-09-02) -- this is
    NOT the behaviour we want, it is the behaviour we have and have chosen not
    to change this pass. See the "KNOWN RESIDUAL, ACCEPTED IN WRITING" comment
    above `_NATIVE_PROBE_DEF`'s own definition for the full reasoning.

    The probe's real discriminator is "does this open with `#!`"; `[ -x ]` is
    a pre-filter resting on an invariant enforced elsewhere (the install
    chain strips the exec bit from installed `.py` sources). A file that is
    executable for any OTHER reason and carries no `#!` -- neither a genuine
    script nor a genuine Mach-O/ELF image -- is classified `_native` anyway.
    If this test ever starts asserting `"script"`, the probe grew a real
    positive discriminator and this docstring (and the module comment it
    cites) are stale and should be deleted along with it -- that would be
    fixing the residual, not breaking the test.
    """
    sh = _sh()
    if not sh:
        import pytest

        pytest.skip("no POSIX sh available on this host")

    body = _shim_body(
        "/fake/coord/bin",
        "coordinator-prepare-commit-msg",
        'exec "$_PY" "$SCRIPT" "$@"',
    )
    probe = re.search(r"_native\(\) \{.*?\}\n", body, re.S).group(0)

    script = tmp_path / "not-a-real-native-image.exe"
    script.write_text("just some text with no shebang line\n", encoding="utf-8")
    script.chmod(0o755)
    checks = f'{probe}_native "{script.as_posix()}" && printf native || printf script\n'
    result = subprocess.run([sh, "-c", checks], capture_output=True, text=True)

    assert result.returncode == 0, result.stderr
    assert result.stdout == "native", (
        "the probe stopped misclassifying an executable, shebang-less, "
        "non-magic file as native -- update the accepted-residual comment "
        "above _NATIVE_PROBE_DEF and this docstring, don't just adjust the "
        "assertion"
    )


# ---------------------------------------------------------------------------
# THE PAIR TEST (2026-09-02). Everything about the native-door cutover was
# verified by asking the PRODUCER's own question -- did I write the image, is
# it manifested, does it resolve, does my report call it healthy -- and the one
# test that asked a CONSUMER's question
# (`test_append_block_runs_an_installed_exe_forwarder_directly`) fabricated the
# WINDOWS artifact shape on a POSIX box, so it went green on macOS against a
# file named `.exe` containing `#!/bin/sh`, a shape macOS cannot produce. No
# test on any platform ever ran a consumer against the artifact its own
# platform actually makes, and 13 repos lost `git commit` for it.
#
# The fixture below is therefore derived from the PRODUCER
# (`door_install.NATIVE_IMAGE_MAGIC`) and branched on the CURRENT platform,
# never hand-typed from a failure report -- a hand-typed fixture is exactly how
# the defect survived. Its teeth are
# `test_pair_fixture_goes_red_without_the_native_probe`: strip
# `_NATIVE_PROBE_DEF` and this must FAIL. Without that control the pair test
# passes on a body that never learned the POSIX half, which is the state this
# suite sat in for four days.
# ---------------------------------------------------------------------------

_INCIDENT_STRINGS = ("Non-UTF-8", "SyntaxError", "can't open file")


def _door_native_magic():
    repo_root = Path(__file__).resolve().parents[3]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from coordinator_core.install.door_install import NATIVE_IMAGE_MAGIC

    return NATIVE_IMAGE_MAGIC


def _install_native_image_as_this_platform_does(tmp_path, script_name):
    """Write the settings-home entry the cutover produces ON THIS PLATFORM.

    POSIX gets the bare name (no extension to signal anything); Windows gets
    the `.exe` sibling. The bytes open with a real magic value from
    `door_install.NATIVE_IMAGE_MAGIC`, so the fixture cannot drift from the
    producer's own definition of a native image.
    """
    magic = _door_native_magic()
    bin_dir = tmp_path / "settings-home" / "bin"
    bin_dir.mkdir(parents=True)
    name = script_name + (".exe" if os.name == "nt" else "")
    image = bin_dir / name
    donor = Path(shutil.which("true") or "/usr/bin/true")
    if donor.exists():
        shutil.copy(donor, image)
        assert image.open("rb").read(8).startswith(magic), (
            "the donor binary does not match door_install.NATIVE_IMAGE_MAGIC — "
            "the fixture is no longer derived from the producer"
        )
    else:
        image.write_bytes(magic[0] + b"\n")
    image.chmod(0o755)
    return tmp_path / "settings-home", image


def _run_both_emitted_hooks(tmp_path, settings_home) -> dict[str, CompletedProcess[str]]:
    bodies = {
        "shim": _shim_body(
            "/fake/coord/bin",
            "coordinator-prepare-commit-msg",
            'exec "$_PY" "$SCRIPT" "$@"',
        ),
        "append": "#!/bin/sh\n" + _append_block(*_APPEND_BLOCK_ARGS) + " || true\n",
    }
    env = dict(os.environ)
    env["COORDINATOR_SETTINGS_HOME"] = settings_home.as_posix()
    env["COORDINATOR_SESSION_ID"] = "pair-test"
    # Trap: the fallback rungs read $HOME; the box's own installed hook there would answer for the fixture.
    env["HOME"] = env["USERPROFILE"] = (tmp_path / "no-such-home").as_posix()
    results = {}
    for label, body in bodies.items():
        hook = tmp_path / f"hook-{label}"
        hook.write_text(_with_unresolvable_interpreter(body), encoding="utf-8")
        results[label] = subprocess.run(
            [_sh(), str(hook)], capture_output=True, text=True, env=env, errors="replace"
        )
    return results


def test_a_cut_over_bin_survives_both_hook_emitters(tmp_path: Path) -> None:
    if not _sh():
        import pytest

        pytest.skip("no POSIX sh available on this host")

    settings_home, _ = _install_native_image_as_this_platform_does(
        tmp_path, "coordinator-prepare-commit-msg"
    )
    for label, result in _run_both_emitted_hooks(tmp_path, settings_home).items():
        assert result.returncode == 0, f"{label}: rc={result.returncode} {result.stderr!r}"
        combined = result.stdout + result.stderr
        for token in _INCIDENT_STRINGS:
            assert token not in combined, (
                f"{label} emitter fed the native image to an interpreter "
                f"({token!r} in output) — this is the 2026-09-02 defect"
            )
        assert "WARNING" not in result.stderr, (
            f"{label}: the interpreter chain was reached, so the image was not "
            f"run directly; stderr={result.stderr!r}"
        )


def test_pair_fixture_goes_red_without_the_native_probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """THE NEGATIVE CONTROL — the reason the pair test has teeth.

    Remove the native probe and the same fixture must reproduce the incident.
    If this test ever passes, the pair test above has stopped discriminating
    and is green on a body that never learned the POSIX half.
    """
    if not _sh() or os.name == "nt":
        import pytest

        pytest.skip("POSIX-only: the control reproduces the POSIX-half defect")

    monkeypatch.setattr(ghi, "_NATIVE_PROBE_DEF", "")
    monkeypatch.setattr(ghi, "_resolve_agent_klabauter_bin_sh", lambda bin_dir, script_name: None)
    monkeypatch.setattr(ghi, "_resolve_klabauter_bin_sh", lambda script_name: None)
    settings_home, _ = _install_native_image_as_this_platform_does(
        tmp_path, "coordinator-prepare-commit-msg"
    )
    results = _run_both_emitted_hooks(tmp_path, settings_home)

    reproduced = any(
        r.returncode != 0
        or any(t in (r.stdout + r.stderr) for t in _INCIDENT_STRINGS)
        or "WARNING" in r.stderr
        for r in results.values()
    )
    assert reproduced, (
        "stripping _NATIVE_PROBE_DEF did NOT break the hook, so the pair test "
        "above proves nothing — the probe is no longer what makes it pass"
    )


def _real_clone(tmp_path: Path) -> Path:
    bare = tmp_path / "origin.git"
    git_setup.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", str(bare), str(clone)], check=True, capture_output=True
    )
    git_setup.run(
        ["git", "-C", str(clone), "config", "user.email", "t@example.com"],
        check=True, capture_output=True,
    )
    git_setup.run(
        ["git", "-C", str(clone), "config", "user.name", "t"],
        check=True, capture_output=True,
    )
    (clone / "f.txt").write_text("x\n")
    git_setup.run(["git", "-C", str(clone), "add", "f.txt"], check=True, capture_output=True)
    git_setup.run(
        ["git", "-C", str(clone), "commit", "-m", "init"],
        check=True, capture_output=True,
    )
    return clone


def test_ensure_hook_skipped_no_root_is_loud_on_stderr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """state/bug-backlog/2026-08-25-hook-emitters-exit-0-having-installed-no-
    *.yaml: `_ensure_hook`'s "skipped-no-root" branch used to return rc 0
    with EMPTY stderr when the checked resolver came back UNRESOLVED --
    indistinguishable from a hook that installed successfully. Reproduced
    against a REAL clone (see `_real_clone`'s own docstring for why a
    `git init` scratch repo does not exercise the same gap), with the
    checked resolver's own verdict forced to UNRESOLVED -- exactly the
    condition `_git_root()` degrades on, per its own docstring.

    Pre-fix: this test fails with an EMPTY captured.err (the exact silent
    shape the backlog entry reports). Falsified against the unfixed branch
    before this fix landed.
    """
    clone = _real_clone(tmp_path)
    monkeypatch.chdir(clone)

    import repo_identity

    monkeypatch.setattr(
        repo_identity,
        "resolve_checked_repo_root",
        lambda explicit_root=None: (
            None,
            {
                "verdict": "UNRESOLVED",
                "session_root": None,
                "resolved_root": None,
                "sid": None,
                "message": "repo-identity (checked resolver): test-forced UNRESOLVED",
            },
        ),
    )

    outcome: list = []
    rc = ghi._ensure_hook(
        bin_dir=str(clone),
        hook_name="prepare-commit-msg",
        script_name="coordinator-prepare-commit-msg",
        marker="coordinator-prepare-commit-msg",
        fresh_body="#!/bin/sh\necho fresh\n",
        append_block="\n# === test ===\necho appended\n",
        header="test header",
        outcome=outcome,
    )

    assert rc == 0, "installer must never fail loudly enough to block a commit"
    assert outcome == ["skipped-no-root"]
    assert not (clone / ".git" / "hooks" / "prepare-commit-msg").exists()

    captured = capsys.readouterr()
    assert "UNRESOLVED" in captured.err, (
        "skipped-no-root must reach stderr loudly -- an empty stderr here "
        "reproduces the exact bug this test guards against"
    )
    assert "WARNING" in captured.err


def _run_shim(body, home, tmp_path) -> CompletedProcess[str]:
    hook = tmp_path / "hook"
    hook.write_text(body, encoding="utf-8")
    hook.chmod(0o755)
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "COORDINATOR_SETTINGS_HOME": str(home / "nosettings")}
    return subprocess.run([_sh(), str(hook)], env=env, capture_output=True, text=True)


def test_shim_resolves_the_installed_cache_root_at_run_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ghi, "_resolve_agent_klabauter_bin_sh", lambda b, s: None)
    monkeypatch.setattr(ghi, "_resolve_klabauter_bin_sh", lambda s: None)
    home = tmp_path / "home"
    cbin = home / ".claude/plugins/cache/agent-coordinator/coordinator/4.3.0/bin"
    cbin.mkdir(parents=True)
    (cbin / "coordinator-prepare-commit-msg").write_text(
        "#!/usr/bin/env python3\nprint('cache-ran')\n", encoding="utf-8"
    )
    body = _shim_body("/dead/baked/bin", "coordinator-prepare-commit-msg", 'exec "$_PY" "$SCRIPT" "$@"')
    r = _run_shim(body, home, tmp_path)
    assert r.returncode == 0 and "cache-ran" in r.stdout


def test_cache_probe_takes_the_marketplace_name_from_the_registered_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    clone = tmp_path / "clone"
    (clone / ".claude-plugin").mkdir(parents=True)
    (clone / ".claude-plugin" / "marketplace.json").write_text(
        json.dumps({"name": "renamed-market", "plugins": [{"name": "coordinator"}]}), encoding="utf-8"
    )
    monkeypatch.setattr(ghi.os.path, "expanduser", lambda p: p.replace("~", str(home), 1))
    assert "/plugins/cache/agent-coordinator/coordinator/*/bin" in ghi._cache_root_probe()
    (home / ".claude" / "plugins").mkdir(parents=True)
    (home / ".claude" / "plugins" / "known_marketplaces.json").write_text(
        json.dumps({"stale-key": {"installLocation": str(clone)}}), encoding="utf-8"
    )
    assert "/plugins/cache/renamed-market/coordinator/*/bin" in ghi._cache_root_probe()


def test_shim_exits_zero_when_no_root_resolves(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ghi, "_resolve_agent_klabauter_bin_sh", lambda b, s: None)
    monkeypatch.setattr(ghi, "_resolve_klabauter_bin_sh", lambda s: None)
    home = tmp_path / "home"
    home.mkdir()
    body = _shim_body("/dead/baked/bin", "coordinator-prepare-commit-msg", 'exec "$_PY" "$SCRIPT" "$@"')
    r = _run_shim(body, home, tmp_path)
    assert r.returncode == 0 and "not found" in r.stderr
    assert "NOTICE" not in r.stderr, "a total miss warns once; the fallback notice is for a hook that still works"


# ---------------------------------------------------------------------------
# A hook that resolves past rung 1 is observable. Until gen 15 only a TOTAL
# miss spoke, so a hook running off a later rung was indistinguishable from a
# healthy one until the last fallback died and it failed open.
# ---------------------------------------------------------------------------


def _plant_cache_script(home, name):
    cbin = home / ".claude/plugins/cache/agent-coordinator/coordinator/4.3.0/bin"
    cbin.mkdir(parents=True)
    (cbin / name).write_text("#!/usr/bin/env python3\nprint('cache-ran')\n", encoding="utf-8")
    return cbin / name


def test_shim_names_the_fallback_rung_it_resolved_through(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ghi, "_resolve_agent_klabauter_bin_sh", lambda b, s: None)
    monkeypatch.setattr(ghi, "_resolve_klabauter_bin_sh", lambda s: None)
    home = tmp_path / "home"
    name = "coordinator-prepare-commit-msg"
    planted = _plant_cache_script(home, name)
    body = _shim_body("/dead/baked/bin", name, 'exec "$_PY" "$SCRIPT" "$@"')
    r = _run_shim(body, home, tmp_path)
    assert r.returncode == 0 and "cache-ran" in r.stdout, "the notice must not stop the hook running"
    notice = [ln for ln in r.stderr.splitlines() if "NOTICE" in ln]
    assert len(notice) == 1, r.stderr
    assert name in notice[0] and planted.name in notice[0] and ".claude/plugins/cache" in notice[0]
    assert "WARNING" not in r.stderr


def test_shim_is_silent_when_the_first_rung_resolves(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ghi, "_resolve_agent_klabauter_bin_sh", lambda b, s: None)
    monkeypatch.setattr(ghi, "_resolve_klabauter_bin_sh", lambda s: None)
    home = tmp_path / "home"
    name = "coordinator-prepare-commit-msg"
    _plant_cache_script(home, name)
    first = home / "nosettings" / "bin"
    first.mkdir(parents=True)
    (first / name).write_text("#!/usr/bin/env python3\nprint('first-ran')\n", encoding="utf-8")
    body = _shim_body("/dead/baked/bin", name, 'exec "$_PY" "$SCRIPT" "$@"')
    r = _run_shim(body, home, tmp_path)
    assert r.returncode == 0 and "first-ran" in r.stdout
    assert r.stderr == ""


def _run_append_block(block, home, tmp_path) -> CompletedProcess[str]:
    hook = tmp_path / "foreign-hook"
    hook.write_text("#!/bin/sh\necho foreign\n" + block + "\n", encoding="utf-8")
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "COORDINATOR_SETTINGS_HOME": str(home / "nosettings")}
    return subprocess.run([_sh(), str(hook)], env=env, capture_output=True, text=True)


def test_append_block_names_the_fallback_rung_it_resolved_through(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ghi, "_resolve_agent_klabauter_bin_sh", lambda b, s: None)
    monkeypatch.setattr(ghi, "_resolve_klabauter_bin_sh", lambda s: None)
    home = tmp_path / "home"
    name = "coordinator-prepare-commit-msg"
    _plant_cache_script(home, name)
    block = _append_block("/dead/baked/bin", name, "coordinator test block", '"$_PY" "$_T" "$@"')
    r = _run_append_block(block, home, tmp_path)
    assert "foreign" in r.stdout and "cache-ran" in r.stdout
    notice = [ln for ln in r.stderr.splitlines() if "NOTICE" in ln]
    assert len(notice) == 1 and name in notice[0] and ".claude/plugins/cache" in notice[0], r.stderr
    assert "WARNING" not in r.stderr


def test_append_block_total_miss_warns_without_the_notice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ghi, "_resolve_agent_klabauter_bin_sh", lambda b, s: None)
    monkeypatch.setattr(ghi, "_resolve_klabauter_bin_sh", lambda s: None)
    home = tmp_path / "home"
    home.mkdir()
    block = _append_block("/dead/baked/bin", "coordinator-prepare-commit-msg", "coordinator test block", '"$_PY" "$_T" "$@"')
    r = _run_append_block(block, home, tmp_path)
    assert "WARNING" in r.stderr and "NOTICE" not in r.stderr


def test_append_to_a_shebangless_hook_gains_a_shebang(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ghi, "_resolve_coord_bin", lambda b, s: str(tmp_path))
    monkeypatch.setattr(ghi, "_helper_present", lambda d, s: True)
    monkeypatch.setattr(ghi, "_resolve_agent_klabauter_bin_sh", lambda b, s: None)
    monkeypatch.setattr(ghi, "_resolve_klabauter_bin_sh", lambda s: None)
    hooks = tmp_path / "repo" / ".git" / "hooks"
    hooks.mkdir(parents=True)
    (hooks / "prepare-commit-msg").write_text("echo foreign\n", encoding="utf-8")
    ghi.ensure_prepare_commit_msg_hook(str(tmp_path), root=str(tmp_path / "repo"))
    assert (hooks / "prepare-commit-msg").read_text().startswith("#!/bin/sh\necho foreign")


def test_fleet_heals_an_unregistered_repo_whose_hook_names_a_coordinator_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ghi, "_resolve_coord_bin", lambda b, s: str(tmp_path))
    monkeypatch.setattr(ghi, "_helper_present", lambda d, s: True)
    monkeypatch.setattr(ghi, "_resolve_agent_klabauter_bin_sh", lambda b, s: None)
    monkeypatch.setattr(ghi, "_resolve_klabauter_bin_sh", lambda s: None)
    reg = tmp_path / "fleet" / "registered"
    other = tmp_path / "fleet" / "unregistered"
    for r in (reg, other):
        (r / ".git" / "hooks").mkdir(parents=True)
    stale = '#!/bin/sh\nexec "$HOME/.claude/plugins/coordinator-claude/coordinator/bin/coordinator-prepare-commit-msg" "$@"\n'  # abs-path-ok: stale-hook fixture text, never executed
    (other / ".git" / "hooks" / "prepare-commit-msg").write_text(stale, encoding="utf-8")
    monkeypatch.setattr(ghi, "_merged_flat_registry", lambda: {"repos.registered": str(reg)})
    ghi.ensure_hooks_fleet(str(tmp_path))
    healed = (other / ".git" / "hooks" / "prepare-commit-msg").read_text()
    assert ghi._hook_gen_stamp_line() in healed


def test_no_session_gate_refuses_inside_claude_code_and_passes_a_human_commit() -> None:
    """Inside Claude Code a missing session id is refused and named, never a
    silent unattributed commit; outside it (no CLAUDECODE) the gate exits 0."""
    from coordinator_core.session.core import SESSION_ENV_PRECEDENCE

    body = _shim_body(
        "/fake/coord/bin",
        "coordinator-prepare-commit-msg",
        'exec "$_PY" "$SCRIPT" "$@"',
        skip_if_all_unset=SESSION_ENV_PRECEDENCE,
    )
    gate = next(ln for ln in body.splitlines() if ln.startswith('[ -z "'))
    assert '[ -n "$CLAUDECODE" ] && {' in gate
    assert "Session-Id" in gate and "1>&2; exit 1;; esac; }" in gate
    assert gate.endswith('[ -z "$COORDINATOR_AGENT_PROVIDER$COORDINATOR_AGENT_VENDOR" ] && exit 0; }')


def test_generated_prepare_gate_executes_native_and_provider_only_identities(tmp_path: Path) -> None:
    """Execute the actual emitted gate with sh, without installing any hook."""
    import shutil
    from coordinator_core.session.core import SESSION_ENV_PRECEDENCE
    shell = shutil.which('sh')
    if not shell:
        pytest.skip('sh unavailable')
    body = _shim_body('/fake/coord/bin', 'coordinator-prepare-commit-msg',
                      'exec "$_PY" "$SCRIPT" "$@"', skip_if_all_unset=SESSION_ENV_PRECEDENCE)
    gate = next(line for line in body.splitlines() if line.startswith('[ -z "'))
    script = tmp_path / 'gate.sh'
    script.write_text(gate + '\nprintf "attribution-reached\\n"\n', encoding='utf-8')
    clean = {key:value for key,value in os.environ.items()
             if key not in {*SESSION_ENV_PRECEDENCE, 'COORDINATOR_AGENT_PROVIDER',
                            'COORDINATOR_AGENT_VENDOR', 'CLAUDECODE'}}
    for identity in ({'CODEX_THREAD_ID':'native-thread'}, {'COORDINATOR_AGENT_PROVIDER':'codex'},
                     {'COORDINATOR_AGENT_VENDOR':'grok'}, {'COORDINATOR_AGENT_PROVIDER':'claude'},
                     {'CLAUDECODE':'1', 'COORDINATOR_AGENT_PROVIDER':'CoDeX'},
                     {'CLAUDECODE':'1', 'COORDINATOR_AGENT_VENDOR':'deepseek'},
                     {'CLAUDECODE':'1', 'CODEX_THREAD_ID':'native-thread'}):
        result = subprocess.run([shell, str(script)], env={**clean, **identity}, capture_output=True, text=True)
        assert result.returncode == 0 and result.stdout == 'attribution-reached\n', (identity, result.stderr)
    human = subprocess.run([shell, str(script)], env=clean, capture_output=True, text=True)
    assert human.returncode == 0 and not human.stdout and not human.stderr
    claude = subprocess.run([shell, str(script)], env={**clean, 'CLAUDECODE':'1'}, capture_output=True, text=True)
    assert claude.returncode == 1 and not claude.stdout and 'Session-Id' in claude.stderr
    invalid = subprocess.run([shell, str(script)], env={**clean, 'CLAUDECODE':'1',
                             'COORDINATOR_AGENT_PROVIDER':'unregistered'}, capture_output=True, text=True)
    assert invalid.returncode == 1 and 'Session-Id' in invalid.stderr
def test_fleet_check_only_header_says_found_stale_not_repaired(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(ghi, "_registry_repo_roots", lambda bin_dir: [("repos.clone", str(tmp_path))])
    monkeypatch.setattr(ghi, "_classify_target", lambda r: "mirror")
    monkeypatch.setattr(ghi, "_unregistered_hooked_repos", lambda registered: [])
    monkeypatch.setattr(ghi, "_hook_points_at_coordinator", lambda r, n: False)
    monkeypatch.setattr(
        ghi,
        "_apply_dispositions",
        lambda key, root, check_only, stale, healed, errored: healed.append("repos.clone post-commit: stale"),
    )
    ghi.ensure_hooks_fleet(str(tmp_path), check_only=True)
    err = capsys.readouterr().err
    assert "found 1 stale hook(s)" in err
    assert "repaired or flagged" not in err


def test_registry_repo_roots_skips_slugs_urls_and_non_strings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        ghi,
        "_merged_flat_registry",
        lambda: {
            "repos.fifa_stats": str(tmp_path / "fifa"),
            "repos.fifa_stats.publish_repo": "owner/repo",
            "repos.remote": "https://example.com/x/y",
            "repos.flag": True,
        },
    )

    assert [key for key, _ in ghi._registry_repo_roots("")] == ["repos.fifa_stats"]


def _run_hook_with_a_failing_forwarder(tmp_path: Path, body: str) -> "CompletedProcess[str]":
    coord_bin = tmp_path / "coord-bin"
    coord_bin.mkdir()
    (coord_bin / "tool").write_text(
        "#!/usr/bin/env python3\nimport sys\nprint('ran', *sys.argv[1:])\n", encoding="utf-8"
    )
    forwarder = tmp_path / "settings-home" / "bin" / "tool"
    forwarder.parent.mkdir(parents=True)
    forwarder.write_text("exit 7\n", encoding="utf-8", newline="\n")
    forwarder.chmod(0o755)
    hook = tmp_path / "hook"
    hook.write_text(body, encoding="utf-8", newline="\n")
    env = dict(os.environ)
    env["COORDINATOR_SETTINGS_HOME"] = (tmp_path / "settings-home").as_posix()
    env["HOME"] = (tmp_path / "home").as_posix()
    env["GIT_INDEX_FILE"] = "next-index-7.lock"
    return subprocess.run(
        [_sh(), str(hook), "MSG"], capture_output=True, text=True, env=env
    )


@pytest.mark.skipif(os.name == "nt", reason="the extensionless native forwarder rung is POSIX-only")
def test_advisory_shim_survives_a_failing_forwarder(tmp_path: Path) -> None:
    invoke = f'"$_PY" "$SCRIPT" "$@" {ghi._INDEX_ARG_SH} || echo "tool failed" 1>&2\nexit 0'
    body = _shim_body((tmp_path / "coord-bin").as_posix(), "tool", invoke, advisory=True)

    result = _run_hook_with_a_failing_forwarder(tmp_path, body)

    assert result.returncode == 0, result.stderr
    assert "tool forwarder exited 7" in result.stderr
    assert result.stdout.strip() == "ran MSG --git-index-file=next-index-7.lock"


@pytest.mark.skipif(os.name == "nt", reason="the extensionless native forwarder rung is POSIX-only")
def test_a_verdict_shim_still_ends_with_its_forwarder_status(tmp_path: Path) -> None:
    body = _shim_body((tmp_path / "coord-bin").as_posix(), "tool", 'exec "$_PY" "$SCRIPT" "$@"')

    result = _run_hook_with_a_failing_forwarder(tmp_path, body)

    assert result.returncode == 7
    assert result.stdout == ""


def test_prepare_commit_msg_is_installed_advisory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    emitted: dict = {}
    monkeypatch.setattr(ghi, "_ensure_hook", lambda bin_dir, **kwargs: emitted.update(kwargs) or 0)
    monkeypatch.setattr(ghi, "_resolve_coord_bin", lambda *args, **kwargs: "/fake/coord/bin")
    monkeypatch.setattr(ghi, "_resolve_agent_klabauter_bin_sh", lambda bin_dir, script_name: None)
    monkeypatch.setattr(ghi, "_resolve_klabauter_bin_sh", lambda script_name: None)

    assert ghi.ensure_prepare_commit_msg_hook("/fake/bin", root=str(tmp_path)) == 0

    body = emitted["fresh_body"]
    forwards = [line for line in body.splitlines() if '"$_fwd" "$@"' in line]
    assert len(forwards) == 2
    assert all("exec" not in line and "&& exit 0;" in line for line in forwards)
    assert 'exec "$_PY"' not in body
    assert body.rstrip().endswith("\nexit 0")
    assert body.count(ghi._INDEX_ARG_SH) == 3
    block = emitted["append_block"]
    assert block.count(ghi._INDEX_ARG_SH) == 2
    assert " || true\n" in block
