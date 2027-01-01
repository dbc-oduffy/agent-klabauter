"""coordinator-install — the discoverable install entry in the settings-home ``bin/``.

An agent that greps ``install`` in ``<settings-home>/bin/`` must find an installer
under this name, not only ``coordinator-uninstall``.

The native program answers ``coordinator-install`` itself, so this module hands
the whole argument list over and installs nothing. When no native program is
there, it names ``agent-klabauter install``.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Optional

_USAGE = """\
usage: coordinator-install [<args>]

Hands over to the native program of the selected engine. When that engine has
none, nothing is installed: run `agent-klabauter install`.
"""

_RUN_INSTEAD = "coordinator-install: nothing was installed here; run `agent-klabauter install`"


def main(argv: "Optional[list[str]]" = None) -> int:
    """Hand `argv` to the native installer; return 1 with the command to run when there is none (0 for --help)."""
    argv = list(sys.argv[1:] if argv is None else argv)
    own = argv[:argv.index("--")] if "--" in argv else argv
    wants_help = "--help" in own or "-h" in own

    from coordinator_core.engine_root import _load_shim, coordinator_engine_root_with_class
    from coordinator_core.install import native_engine

    try:
        engine_root, _cls = coordinator_engine_root_with_class()
        unresolved = None if engine_root else _load_shim().unresolved_engine_message()
    except Exception as exc:
        engine_root, unresolved = None, f"coordinator-install: could not resolve the engine: {exc}\n"

    if engine_root:
        native_engine.run_instead(str(Path(engine_root)), "coordinator-install", *argv, wait=True)

    if wants_help:
        print(_USAGE, end="")
        return 0
    if unresolved:
        print(unresolved, end="", file=sys.stderr)
        return 1
    print(_RUN_INSTEAD, file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
