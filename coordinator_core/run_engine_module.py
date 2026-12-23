"""Argv-only launcher: `run_engine_module.py ROOT [--home HOME] MODULE [ARGS...]` runs an engine module as `__main__`.

Carries no quote-dependent token, so a command naming it survives an extra shell re-split. ROOT `-` resolves the
engine root: COORDINATOR_ENGINE_ROOT, else an importable `coordinator_core`, else `machine-local get repos.agent_klabauter`.
"""
import os
import runpy
import shutil
import subprocess
import sys
from importlib import util
from pathlib import Path


def _resolve_root(module: str) -> "str | None":
    """The engine root to import `module` from, or None when `coordinator_core` is already importable."""
    root = os.environ.get("COORDINATOR_ENGINE_ROOT")
    if not root and not util.find_spec("coordinator_core"):
        ml = shutil.which("machine-local")
        if ml:
            found = subprocess.run([ml, "get", "repos.agent_klabauter"], capture_output=True, text=True,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()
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
