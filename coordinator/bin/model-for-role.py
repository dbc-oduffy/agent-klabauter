#!/usr/bin/env python3
"""model-for-role.py -- print the model a family runs for a role, agent type or tier.

Usage: model-for-role.py <family> <role|agent-type|tier>

The second argument is one of: a tier number (`3`), an agent type naming a definition
(`coordinator:executor`, whose frontmatter tier is read), or a role alias (executor, reviewer,
em, planner, scout). Every path resolves through coordinator_core.agent_pipe.model_tiers
(`resolve` / `model_for_agent`) over the one numbered tier table, so a family's cell for a tier
lives in one place. The root is this file's own location, never the cwd.

Exit codes: 0 model id on stdout; 2 usage error or unknown family/role; 3 BLOCKED, the family
has no populated cell at or below the tier (stderr names the family and tier).
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

ROLE_ALIASES = {
    "executor": "coordinator:executor",
    "reviewer": "coordinator:code-reviewer",
    "em": "launch:em",
    "planner": "launch:em",
    "scout": "tier:1",
}


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[0] in ("-h", "--help"):
        print("usage: model-for-role <family> <role|agent-type|tier>", file=sys.stderr)
        return 2
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from coordinator_core.agent_pipe.model_tiers import (
        LAUNCH_TIERS,
        ModelSlotBlocked,
        model_for_agent,
        resolve,
    )

    family, name = argv
    try:
        target = ROLE_ALIASES.get(name, name)
        if target.startswith("launch:"):
            print(resolve(family, LAUNCH_TIERS[target.partition(":")[2]])[1])
        elif target.startswith("tier:") or target.isdecimal():
            number = target.rpartition(":")[2]
            if not number.isdecimal():
                print(f"model-for-role: tier must be a number, got {name!r}", file=sys.stderr)
                return 2
            print(resolve(family, number)[1])
        elif ":" in target:
            print(model_for_agent(family, target))
        else:
            print(f"model-for-role: unknown role {name!r}; known: {sorted(ROLE_ALIASES)}", file=sys.stderr)
            return 2
    except ModelSlotBlocked as exc:
        print(str(exc), file=sys.stderr)
        return 3
    except ValueError as exc:
        print(f"model-for-role: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
