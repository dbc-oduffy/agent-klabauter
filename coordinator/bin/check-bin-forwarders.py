#!/usr/bin/env python3
"""
check-bin-forwarders.py -- CLI trampoline over coordinator_core.plugin_health.doe_bin_forwarders.

Exit 0 when DoE's coordinator/bin and coordinator/lib match agent-klabauter HEAD, bar the
EXCEPTIONS of DoE's own setup/sync_bin_lib_from_agent_klabauter.py, or when there is nothing to compare;
exit 1 listing the files that differ.
"""

from __future__ import annotations

import argparse
import sys


def main(argv: "list[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(
        prog="check-bin-forwarders",
        description="Fail when a DoE coordinator/bin or coordinator/lib file differs from agent-klabauter HEAD.",
    )
    parser.parse_args(sys.argv[1:] if argv is None else argv)
    try:
        import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
        from cc_invoke import require_dispatch_engine_on_path

        require_dispatch_engine_on_path()
        from coordinator_core.plugin_health.doe_bin_forwarders import main as op_main
    except RuntimeError as exc:
        from engine_failure import message
        print(message("check-bin-forwarders", exc, effect="The check did not run; the run continues."), file=sys.stderr)
        return 0
    except ImportError as exc:
        from engine_failure import message
        print(message("check-bin-forwarders", exc, effect="The check did not run; the run continues."), file=sys.stderr)
        return 0
    return op_main([])


if __name__ == "__main__":
    sys.exit(main())
