#!/usr/bin/env python3
"""Enroll Muse root sessions and drain pending messages on UserPromptSubmit."""
import argparse
import json
import os
import sys

from _unimatrix.adapters.muse import handle_hook
from _unimatrix.off_switch import is_off


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings-home", help="coordinator settings directory")
    args = parser.parse_args()
    if args.settings_home:
        os.environ["COORDINATOR_SETTINGS_HOME"] = args.settings_home
    if is_off():
        return
    try:
        handle_hook(json.load(sys.stdin), lambda output: print(json.dumps(output), flush=True))
    except (OSError, ValueError):
        return


if __name__ == "__main__":
    main()
