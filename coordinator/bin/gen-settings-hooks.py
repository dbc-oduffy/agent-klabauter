#!/usr/bin/env python3

from __future__ import annotations

INSTALL_CLASS = True

import os
import sys

def _import_main():
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import require_dispatch_engine_on_path

    agent_klabauter_root = require_dispatch_engine_on_path()
    from coordinator_core.install.gen_settings_hooks import main as _op_main
    return _op_main


def main(argv: "list[str] | None" = None) -> int:
    try:
        op_main = _import_main()
    except (RuntimeError, ImportError) as exc:
        import engine_failure

        print(engine_failure.message("gen-settings-hooks.py", exc, effect=engine_failure.EFFECT_NOT_RUN), file=sys.stderr)
        print("settings_hooks_seed: failed (engine-root transport failure)")
        return 3
    return op_main((sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":
    sys.exit(main())
