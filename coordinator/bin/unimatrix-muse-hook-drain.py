#!/usr/bin/env python3
"""Enroll Muse roots and hand off pending messages on UserPromptSubmit, PostToolUse and PreLLMCall."""

from __future__ import annotations
import argparse
import json
import os
import sys

from _unimatrix.adapters.muse import handle_hook, register_identity
from _unimatrix.off_switch import is_off


def resolve_roots(explicit_settings=None, explicit_engine=None) -> tuple:
    """(engine root or None, error text or None); also pins COORDINATOR_SETTINGS_HOME for this process."""
    from _unimatrix.hook_roots import effective_engine_root, hook_settings_home
    if explicit_settings:
        os.environ["COORDINATOR_SETTINGS_HOME"] = explicit_settings
    elif not os.environ.get("COORDINATOR_SETTINGS_HOME", "").strip():
        os.environ["COORDINATOR_SETTINGS_HOME"] = str(hook_settings_home(__file__))
    try:
        return str(effective_engine_root(__file__, explicit_engine)), None
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings-home", help="coordinator settings directory")
    parser.add_argument("--engine-root", help="engine checkout; used while it exists, else the registry answers")
    args = parser.parse_args()
    root, error = resolve_roots(args.settings_home, args.engine_root)
    if is_off():
        return
    try:
        handle_hook(json.load(sys.stdin), lambda output: print(json.dumps(output), flush=True),
                    identity=lambda payload: register_identity(payload, root, error))
    except (OSError, ValueError):
        return


if __name__ == "__main__":
    main()
