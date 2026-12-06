
from __future__ import annotations

import os
import sys
from pathlib import Path

_LIB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bin", "lib")
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)
from cc_invoke import require_dispatch_engine_on_path  # noqa: E402


def _import_main():
    agent_klabauter_root = require_dispatch_engine_on_path()
    from coordinator_core.ops.register_discovered_repos import main as _op_main
    return _op_main


def main() -> None:
    self_dir = Path(os.path.dirname(os.path.abspath(__file__)))
    try:
        op_main = _import_main()
    except (RuntimeError, ImportError) as exc:
        from engine_failure import message

        print(
            message(
                "register-discovered-repos.py",
                exc,
                effect="No repos were registered; the caller continues without them.",
            ),
            file=sys.stderr,
        )
        sys.exit(0)
    sys.exit(op_main(sys.argv[1:], self_dir=self_dir))


if __name__ == "__main__":
    main()
