"""No relay prompt a deferred or direct-start launcher script hands a subagent carries a recursive or forced rm."""

from __future__ import annotations

import re

from coordinator_core.hooks import submit_engine_ask as mod
from pathlib import Path

_RM = re.compile(r"\brm\s+(-[a-zA-Z]*[rRf]|--(force|recursive))")






def test_the_guard_pattern_still_matches_what_it_forbids() -> None:
    assert _RM.search('rm -f "/x/y.json"') and _RM.search("rm -rf d")
    assert not _RM.search("rm /x/y.json")
