#!/usr/bin/env python3
"""Launch vibe with coordinator EM defaults. See vibe-coordinator.py."""
import runpy
from pathlib import Path

runpy.run_path(str(Path(__file__).with_name("vibe-coordinator.py")), run_name="__main__")
