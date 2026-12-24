#!/usr/bin/env python3
"""cadence-push-job.py -- detached entry for the cadence push job; delegates to push_background.main."""

from __future__ import annotations

import lib  # noqa: E402,F401 -- bootstraps coordinator/bin/lib onto sys.path
from cc_invoke import ensure_engine_on_path  # noqa: E402

ensure_engine_on_path(__file__)

from coordinator_core.warm.push_background import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
