#!/usr/bin/env python3
"""cadence-push-job.py -- detached entry for the cadence push job; delegates to push_background.main."""

from __future__ import annotations

import sys
from pathlib import Path

_ENGINE_ROOT = Path(__file__).resolve().parents[2]
if str(_ENGINE_ROOT) not in sys.path:
    sys.path.insert(0, str(_ENGINE_ROOT))

from coordinator_core.warm.push_background import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
