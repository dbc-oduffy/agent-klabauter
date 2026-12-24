#!/usr/bin/env python3
"""Build a pinned diagnostic Codex into one host-selected settings profile.

Run on Darwin with --source pointing to a clean dedicated rust-v0.171.0
checkout, --settings-home selecting the launcher profile and --socket-directory
selecting an existing private host directory outside workspace write grants.
The command patches the dedicated checkout. Cargo must have the pinned
dependencies cached. Use --cargo-config for an offline source replacement.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

BASE = "ccf9be8cc458bd6b8336fe84d68d8893f2691a5e"
PATCH = Path(__file__).with_name("darwin-private-diagnostics.patch")
MANAGED_ROLE_PATCH = Path(__file__).with_name("darwin-private-managed-em-role.patch")
# Upstream's release tag changed workspace versions without refreshing Cargo.lock.
RESOLVED_LOCK = "05c5b672b121ec8aac65a2a5d642a6a0a3cb37bfe08d491f62a1808a7c08ad1f"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def build(source, settings, directory, config, *, host_submit=False, managed_em_role_hooks=None) -> None:
    if sys.platform != "darwin":
        raise SystemExit("darwin-only endpoint")
    if directory.is_symlink() or directory.stat().st_uid != os.getuid() or directory.stat().st_mode & 0o077:
        raise SystemExit("socket directory must be private and host-owned")
    directory = directory.resolve(strict=True)
    if len(os.fsencode(directory / "diagnostic.sock")) >= 104:
        raise SystemExit("socket pathname exceeds 103 bytes")
    git = ["git", "-C", str(source)]
    if (subprocess.check_output([*git, "rev-parse", "HEAD"], text=True, stdin=subprocess.DEVNULL,
                                creationflags=_NO_WINDOW).strip() != BASE
            or subprocess.check_output([*git, "status", "--porcelain", "--untracked-files=all"],
                                       stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)):
        raise SystemExit("a clean dedicated checkout of " + BASE + " is required")
    managed_hooks = None
    if managed_em_role_hooks is not None:
        if not host_submit:
            raise SystemExit("managed EM role projection requires a private host-submit generation")
        managed_hooks = json.loads(managed_em_role_hooks.read_bytes())
        keys = {"hooks_path", "startup_command", "prompt_command"}
        if (not isinstance(managed_hooks, dict) or set(managed_hooks) != keys
                or any(not isinstance(value, str) or not value for value in managed_hooks.values())
                or not Path(managed_hooks["hooks_path"]).is_absolute()):
            raise SystemExit("managed EM role hooks require an absolute hooks_path and both exact commands")
    patches = [str(PATCH)]
    if managed_hooks is not None:
        patches.append(str(MANAGED_ROLE_PATCH))
    subprocess.run([*git, "apply", *patches], check=True, stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    workspace = source / "codex-rs"
    env = {**os.environ, "CODEX_BUILD_PRIVATE_DIAGNOSTIC_DIRECTORY": str(directory)}
    env.pop("CODEX_BUILD_HOST_SUBMIT_V1", None)
    env.pop("CODEX_BUILD_MANAGED_EM_HOOKS", None)
    if managed_hooks is not None:
        env["CODEX_BUILD_MANAGED_EM_HOOKS"] = json.dumps(managed_hooks, sort_keys=True)
    if host_submit:
        env["CODEX_BUILD_HOST_SUBMIT_V1"] = "1"
    cargo = ["cargo", *(["--config", str(config.resolve())] if config else [])]
    lock = workspace / "Cargo.lock"
    release_lock = lock.read_bytes().replace(b'\nversion = "0.0.0"\n', b'\nversion = "0.171.0"\n')
    if hashlib.sha256(release_lock).hexdigest() != RESOLVED_LOCK:
        raise SystemExit("resolved dependencies differ from the qualified release lock")
    lock.write_bytes(release_lock)
    subprocess.run(
        [*cargo, "build", "--offline", "--locked", "-j2",
         "-p", "codex-cli", "--bin", "codex", "-p", "codex-code-mode-host", "--bin", "codex-code-mode-host"],
        cwd=workspace, env=env, check=True, stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW,
    )
    target = Path(env.get("CARGO_TARGET_DIR", "target"))
    binaries = workspace / target / "debug"
    root = settings / ("native-host-submit-v1" if host_submit else "native-diagnostics")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.is_symlink() or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
        raise SystemExit("diagnostic installation directory must be private and host-owned")
    generation = Path(tempfile.mkdtemp(dir=root, prefix="build-"))
    for executable in ("codex", "codex-code-mode-host"):
        shutil.copy2(binaries / executable, generation / executable)
    if host_submit:
        door = Path(__file__).resolve().parents[1] / "coordinator_core/warm/door"
        subprocess.run(["cc", "-O2", "-std=c11", f'-DPYTHON_BIN="{sys.executable}"', "-o", str(generation / "coordinator-invoke"),
                        str(door / "door_posix.c"), str(door / "door_core.c")], check=True, stdin=subprocess.DEVNULL,
                       creationflags=_NO_WINDOW)
    (generation / "socket-directory").write_text(str(directory))
    with tempfile.TemporaryDirectory(dir=root) as staging:
        link = Path(staging) / "current"
        link.symlink_to(generation, target_is_directory=True)
        os.replace(link, root / "current")
    print(json.dumps({"native": str(generation / "codex"), "socket_directory": str(directory), "base": BASE}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("source", "settings-home", "socket-directory"):
        parser.add_argument("--" + option, type=Path, required=True)
    parser.add_argument("--cargo-config", type=Path)
    parser.add_argument("--host-submit", action="store_true",
                        help="install the v1 submit client and a native build scoped to submit.sock")
    parser.add_argument(
        "--managed-em-role-hooks", type=Path,
        help="offline treatment: pin the managed hooks_path, startup_command and prompt_command from a private profile",
    )
    args = parser.parse_args()
    build(
        args.source.resolve(), args.settings_home.resolve(), args.socket_directory, args.cargo_config,
        host_submit=args.host_submit, managed_em_role_hooks=args.managed_em_role_hooks,
    )
