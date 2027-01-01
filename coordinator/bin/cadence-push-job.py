#!/usr/bin/env python3
"""cadence-push-job.py -- detached entry for the cadence push job; delegates to push_background.main."""

from __future__ import annotations


def main(argv: "list | None" = None) -> int:
    import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import ensure_engine_on_path

    ensure_engine_on_path(__file__)
    from coordinator_core.warm.push_background import main as push_main

    return push_main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
