"""Argv-only launcher: `run_engine_module.py ROOT [--home HOME] MODULE [ARGS...]` runs an engine module as `__main__`.

Carries no quote-dependent token, so a command naming it survives an extra shell re-split. ROOT `-` resolves the
engine root: COORDINATOR_ENGINE_ROOT, else an importable `coordinator_core`, else the registry key `repos.agent_klabauter`.
"""
import os
import runpy
import shutil
import sys
from importlib import util
from pathlib import Path


# Under the 120 s a caller's shell command gets by default, so the refusal is printed rather than the call killed.
PROGRAM_TIMEOUT_S = 30


def _registered_root() -> "str | None":
    """`machine-local get repos.agent_klabauter`, or None; needs `machine-local` on PATH.

    Answered in-process by the reader that forwarder would load: beside itself, else in the settings
    home. With no such reader, or one this interpreter cannot load, the program is started.
    """
    ml = shutil.which("machine-local")
    if not ml:
        return None
    home = os.environ.get("COORDINATOR_SETTINGS_HOME") or os.path.join(
        os.environ.get("CLAUDE_HOME") or os.environ.get("HOME") or os.environ.get("USERPROFILE") or "",
        ".agent-coordinator-settings",
    )
    candidates = (os.path.dirname(ml), os.path.dirname(os.path.realpath(ml)), os.path.join(home, "bin"))
    reader = next((p for p in (os.path.join(d, "_machine_local.py") for d in candidates) if os.path.isfile(p)), None)
    module = None
    if reader:
        try:
            spec = util.spec_from_file_location("_machine_local_in_process", reader)
            module = util.module_from_spec(spec)
            spec.loader.exec_module(module)
        except (Exception, SystemExit):  # the reader exits at import on a version-guard trip
            module = None
    if not hasattr(module, "resolve_one"):
        import subprocess

        try:
            done = subprocess.run([ml, "get", "repos.agent_klabauter"], capture_output=True, text=True,
                                  timeout=PROGRAM_TIMEOUT_S,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            sys.exit(f"coordinator engine root unresolved: `{ml} get repos.agent_klabauter` gave no answer in "
                     f"{PROGRAM_TIMEOUT_S}s. Set COORDINATOR_ENGINE_ROOT, or run that command to see why it hangs.")
        return done.stdout.strip() or None
    # Only the reader's own CLI entry arms the repo-scan limit.
    if hasattr(module, "_scan_budget_s") and hasattr(module, "_SCAN_BUDGET_S"):
        module._scan_budget_s = module._SCAN_BUDGET_S
    try:
        rc, value = module.resolve_one("repos.agent_klabauter", layers=None)
    except (Exception, SystemExit):  # a malformed registry file exits inside the read
        return None
    return value if rc == 0 else None


def _resolve_root(module: str) -> "str | None":
    """The engine root to import `module` from, or None when `coordinator_core` is already importable."""
    root = os.environ.get("COORDINATOR_ENGINE_ROOT")
    if not root and not util.find_spec("coordinator_core"):
        found = _registered_root()
        if found and os.path.isdir(os.path.join(found, "coordinator_core")):
            root = found
    if not root and not util.find_spec("coordinator_core"):
        sys.exit(
            "coordinator engine root unresolved for " + module + ": COORDINATOR_ENGINE_ROOT is unset and "
            "machine-local has no repos.agent_klabauter. Fetch agent-klabauter, then: "
            "machine-local set repos.agent_klabauter <its checkout>"
        )
    return root


def _validate_root(root: str, module: str) -> None:
    path = os.path.join(root, *module.split(".")) + ".py"
    if not (os.path.isabs(root) and os.path.isfile(path)):
        pkg = os.path.join(root, *module.split("."), "__main__.py")
        if not (os.path.isabs(root) and os.path.isfile(pkg)):
            sys.exit("Invalid COORDINATOR_ENGINE_ROOT for " + module + ": " + root)


def main(argv: "list[str]") -> None:
    """Parse `ROOT [--home HOME] MODULE [ARGS...]`, set up the import path and environment, run MODULE as `__main__`."""
    if len(argv) < 2:
        sys.exit("usage: run_engine_module.py ROOT [--home HOME] MODULE [ARGS...]")
    root, rest = argv[0], argv[1:]
    home = None
    if rest and rest[0] == "--home":
        if len(rest) < 3:
            sys.exit("usage: run_engine_module.py ROOT [--home HOME] MODULE [ARGS...]")
        home, rest = Path(rest[1]), rest[2:]
    module, args = rest[0], rest[1:]

    script_dir = os.path.dirname(os.path.abspath(__file__))
    sys.path[:] = [p for p in sys.path if os.path.abspath(p or os.getcwd()) != script_dir]

    root = _resolve_root(module) if root == "-" else root
    if root is not None:
        _validate_root(root, module)
        sys.path.insert(0, root)
        os.environ["PYTHONPATH"] = root
        os.environ["COORDINATOR_ENGINE_ROOT"] = root
        if home is not None:
            from coordinator_core.install.engine_interpreter import engine_site_dir, stamp

            site = str(engine_site_dir(home))
            sys.path[:1] = [root, site] if stamp(home) == tuple(sys.version_info[:2]) else [root]

    sys.argv[:] = [module, *args]
    runpy.run_module(module, run_name="__main__", alter_sys=True)


if __name__ == "__main__":
    main(sys.argv[1:])
