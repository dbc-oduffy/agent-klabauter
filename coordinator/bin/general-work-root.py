#!/usr/bin/env python3
"""general-work-root: resolve or create the machine-local general-work landing folder.

Verbs: `path`; `ensure` (converges a registered checkout, adopting one already on the box, and
creates nothing); `ensure --create` (a person's explicit request, may create when no checkout
exists). `--json` emits {"root", "exists", "git"}. Exit 2 when the `_general_work` implementation is
unresolvable; 3 when there is no registered checkout, the registry cannot be read, or the root
conflicts; 4 when several unregistered checkouts exist (paths on stdout, or {"matches": [...]}).
Authored in agent-klabauter; DoE consumes it. `coordinator_core.install.general_work_ensure` loads this file
and calls `main(["ensure", "--json"])`.
"""
import argparse
import importlib.util
import inspect
import json
import os
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

INSTALL_CLASS = True  # registers the general-work checkout; see door_install.declared_install_class

_REGISTRY_KEY = "repos.agent_coordinator"
# trap: repos.coordinator_claude is the retired name of the agent-coordinator key; it stays a fallback
# for a box that never re-registered. repos.content_root answers where the machine-local CLI knows a
# path the direct registry reader does not see.
_REGISTRY_KEYS = (_REGISTRY_KEY, "repos.content_root", "repos.coordinator_claude")


_CREATE_COMMAND = "general-work-root ensure --create"
_EXIT_REFUSED = 3
_EXIT_AMBIGUOUS = 4


def _require_engine() -> None:
    lib = str(Path(__file__).resolve().parent / "lib")
    if lib not in sys.path:
        sys.path.insert(0, lib)
    from cc_invoke import require_engine_on_path

    require_engine_on_path(__file__)


def _scripts_dirs() -> "Iterator[Path]":
    """Candidate dirs holding DoE's `_general_work.py`: the mirror-shaped sibling, then the registered coordinator-claude root."""
    here = Path(__file__).resolve().parent
    yield here.parent / "hooks" / "scripts"
    _require_engine()
    try:
        from coordinator_core import machine_resolver

        roots = [machine_resolver.registry_get(key) for key in _REGISTRY_KEYS]
    except Exception:
        roots = []
    for root in filter(None, roots):
        yield Path(root) / "hooks" / "scripts"
        yield Path(root) / "coordinator" / "hooks" / "scripts"


def _load_general_work() -> "ModuleType | None":
    """Load `_general_work` with its hooks dir on `sys.path` (it imports siblings); None when unresolved."""
    for scripts in _scripts_dirs():
        target = scripts / "_general_work.py"
        if not target.is_file():
            continue
        if str(scripts) not in sys.path:
            sys.path.insert(0, str(scripts))
        spec = importlib.util.spec_from_file_location("_general_work", target)
        module = importlib.util.module_from_spec(spec)
        sys.modules["_general_work"] = module
        spec.loader.exec_module(module)
        return module
    return None


def _say(line: str) -> None:
    print(f"general-work-root: {line}", file=sys.stderr)


def _register_command(path: object) -> str:
    return f'machine-local set coordinator.general_work_root "{path}"'


def _no_checkout_line(state) -> str:
    value = state.registered
    if not value:
        why = "coordinator.general_work_root is unset"
    elif not Path(value).is_dir():
        why = f"folder absent: {value}"
    else:
        why = f"folder is not a checkout: {value}"
    if state.searched_by_name:
        why += "; searched this box by repo name"
    if len(state.matches) > 1:
        found = ", ".join(str(m) for m in state.matches)
        advice = f"checkouts are at {found}; register one: {_register_command('<folder>')}"
    elif state.matches:
        advice = f"a checkout is at {state.matches[0]}; register it: {_register_command(state.matches[0])}"
    else:
        advice = f"to create one run: {_CREATE_COMMAND}"
    return f"no registered general-work folder is on this box ({why}); nothing was created; {advice}"


def _prepare_ensure(create: bool, as_json: bool) -> "tuple[int | None, Path | None]":
    """(exit code or None, registered checkout or None) decided from the registry before any load."""
    _require_engine()
    from coordinator_core import machine_resolver
    from coordinator_core.install import repo_discovery

    reason = repo_discovery.unreadable_registry()
    if reason:
        _say(
            f"the machine-local registry cannot be read ({reason}); nothing was created; "
            f"repair it, then run: {_CREATE_COMMAND}"
        )
        return _EXIT_REFUSED, None
    state = repo_discovery.resolve_general_work(
        machine_resolver.registry_get, machine_resolver.registry_set, machine_resolver.merged_flat_registry()
    )
    if state.adopted:
        _say(f"adopted the general-work checkout already on this box: {state.adopted}")
    if state.root is not None:
        return None, state.root
    if len(state.matches) > 1 and state.registrable:
        _say(
            "several general-work checkouts were found and none is registered; register one: "
            + _register_command("<folder>")
        )
        matches = [str(m) for m in state.matches]
        print(json.dumps({"matches": matches}) if as_json else "\n".join(matches))
        return _EXIT_AMBIGUOUS, None
    if create and not state.matches:
        return None, None
    _say(_no_checkout_line(state))
    return _EXIT_REFUSED, None


def _same_folder(a: Path, b: Path) -> bool:
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def _ensure(general_work, registered: "Path | None") -> "Path | None":
    """Converge `registered`, or create when it is None; None when the implementation would act elsewhere."""
    if registered is None:
        if "create" in inspect.signature(general_work.ensure_root).parameters:
            return general_work.ensure_root(create=True)
        return general_work.ensure_root()
    acting = general_work.resolve_root()
    if not _same_folder(acting, registered):
        _say(
            f"the general-work implementation would act on {acting}, not the registered checkout "
            f"{registered}; nothing was created; run: {_register_command(registered)}"
        )
        return None
    return general_work.ensure_root()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="general-work-root")
    ap.add_argument("verb", choices=("path", "ensure"))
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--create", action="store_true", help="ensure only: create the folder when none exists")
    args = ap.parse_args(argv)
    if args.create and args.verb != "ensure":
        ap.error("--create applies to ensure only")
    registered = None
    try:
        if args.verb == "ensure":
            code, registered = _prepare_ensure(args.create, args.json)
            if code is not None:
                return code
        general_work = _load_general_work()
    except Exception as exc:
        lib = str(Path(__file__).resolve().parent / "lib")
        if lib not in sys.path:
            sys.path.insert(0, lib)
        import engine_failure

        if engine_failure.is_engine_failure(exc):
            print(
                engine_failure.message("general-work-root", exc, effect="No general-work folder was resolved."),
                file=sys.stderr,
            )
        else:
            _say(f"cannot resolve the general-work folder: {exc}")
        return 2
    if general_work is None:
        print(
            f"general-work-root: _general_work unresolvable; register {_REGISTRY_KEY} to an agent-coordinator checkout",
            file=sys.stderr,
        )
        return 2
    try:
        root = _ensure(general_work, registered) if args.verb == "ensure" else general_work.resolve_root()
    except getattr(general_work, "RootAbsent", ()):
        _say(f"no registered general-work folder is on this box; to create one run: {_CREATE_COMMAND}")
        return _EXIT_REFUSED
    except general_work.RootRefused as exc:
        _say(
            f"refused: {exc.root} conflicts with {exc.conflict}; "
            f"set {general_work.KEY} to a folder outside every checkout"
        )
        print(exc.conflict)
        return _EXIT_REFUSED
    if root is None:
        return _EXIT_REFUSED
    if args.json:
        print(json.dumps({"root": str(root), "exists": root.exists(), "git": (root / ".git").exists()}))
    else:
        print(root)
    return 0


if __name__ == "__main__":
    sys.exit(main())
