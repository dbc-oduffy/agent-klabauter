"""K1 startup-token measurement of a headless claude worker, launched with the argv `run_agent` composes.

Builds each variant's argv by calling `headless_agents.run_agent` with its spawn door replaced by a capture,
so the printed flags are the engine's own composition, never a hand-copied list. Then runs one trivial
`claude -p` turn on sonnet with that argv and sums input + cache_creation + cache_read from the JSON usage.
Variant B is the base (no worker scope); variant W is `lane_agent_opts("xs", "executor")` with the model
forced to sonnet. Spends two live model turns on the installed build: run it by hand, never from a test.

Usage: python coordinator_core/benchmarks/worker_lean_launch_k1.py [--variant B|W|both] [--budget 11200]
Exit 0 when every measured W total is within budget (or only B was asked), 1 when scope flags are missing or W is over budget,
2 when W produced no usage.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from coordinator_core.ops.dispatch_emit.lane_agent_opts import lane_agent_opts  # noqa: E402
from coordinator_core.ops.workflow_fire import headless_agents  # noqa: E402
from coordinator_core.win_portability import no_console_creationflags  # noqa: E402

TRIVIAL_PROMPT = "Reply with the single word ok."
DEFAULT_BUDGET = 11200
BASELINE_TOTAL = 15167
FLOOR_TOTAL = 10045


class _Captured(Exception):
    """Raised by the capture door once run_agent has composed its claude argv and env."""

    def __init__(self, argv: list[str], env: dict[str, str]) -> None:
        super().__init__("argv captured")
        self.argv = argv
        self.env = env


def prompt_tokens(usage: dict[str, Any]) -> int:
    """input + cache_creation + cache_read tokens of one claude JSON `usage` object."""
    return sum(int(usage.get(k) or 0) for k in (
        "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))


def variant_options(variant: str) -> dict[str, Any]:
    """agent() options for a variant: B is the lane opts without the worker scope, W is the lane opts as emitted."""
    opts = lane_agent_opts("xs", "executor")
    opts["model"] = "sonnet"
    if variant == "B":
        opts.pop("workerScope", None)
    elif variant != "W":
        raise ValueError(f"unknown variant {variant!r}")
    return opts


def engine_launch(variant: str, artifact_dir: Path) -> tuple[list[str], dict[str, str]]:
    """The (argv, env) `run_agent` would spawn for this variant, captured before the child starts."""

    def capture(argv: list[str], prompt: str, *, env: dict[str, str], **_kwargs: Any) -> None:
        raise _Captured(list(argv), dict(env))

    original = headless_agents._run_admitted
    headless_agents._run_admitted = capture
    try:
        headless_agents.run_agent(
            TRIVIAL_PROMPT, variant_options(variant), repo_root=REPO_ROOT, artifact_dir=artifact_dir,
            backend="claude", parent_session_id="k1-measure")
    except _Captured as got:
        return got.argv, got.env
    finally:
        headless_agents._run_admitted = original
    raise RuntimeError("run_agent returned without reaching the spawn door")


def measure(variant: str) -> dict[str, Any]:
    """Run one trivial turn with the engine argv for `variant` and return its flags, usage and total."""
    with tempfile.TemporaryDirectory(prefix=f"k1-{variant}-") as tmp:
        argv, env = engine_launch(variant, Path(tmp))
        # The engine's child env is allowlisted, so the benchmark origin is carried across by name.
        for key in ("USER", "LOGNAME", "COORDINATOR_INVOCATION_ORIGIN"):
            if key in os.environ:
                env.setdefault(key, os.environ[key])
        proc = subprocess.run(
            argv, input=TRIVIAL_PROMPT, env=env, cwd=REPO_ROOT, capture_output=True, text=True, timeout=300,
            **no_console_creationflags())
    row: dict[str, Any] = {
        "variant": variant, "argv": argv[1:], "scope_env": env.get("COORDINATOR_WORKER_SCOPE"),
        "scoped": "--setting-sources" in argv and "--plugin-dir" in argv and env.get("COORDINATOR_WORKER_SCOPE") == "1",
        "rag_grant": "--mcp-config" in argv,
    }
    try:
        payload = json.loads(proc.stdout)
        usage = payload.get("usage", {})
        row.update(total=prompt_tokens(usage), usage=usage, cost_usd=payload.get("total_cost_usd"),
                   is_error=payload.get("is_error"))
    except ValueError:
        row.update(total=None, error=(proc.stdout or proc.stderr)[-400:])
    return row


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--variant", choices=("B", "W", "both"), default="both")
    parser.add_argument("--budget", type=int, default=DEFAULT_BUDGET)
    args = parser.parse_args(argv)
    variants = ("B", "W") if args.variant == "both" else (args.variant,)
    rows = [measure(v) for v in variants]
    print(json.dumps({"baseline": BASELINE_TOTAL, "floor": FLOOR_TOTAL, "budget": args.budget, "rows": rows}, indent=1))
    for row in rows:
        if row["variant"] != "W":
            continue
        if row["total"] is None:
            print(f"K1 W: no usage measured: {row.get('error')}", file=sys.stderr)
            return 2
        if not row["scoped"]:
            print("K1 W: scope flags or COORDINATOR_WORKER_SCOPE missing from the engine argv", file=sys.stderr)
            return 1
        if row["total"] > args.budget:
            print(f"K1 W: {row['total']} tokens exceeds budget {args.budget}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    from coordinator_core.benchmarks import declare_benchmark_origin

    declare_benchmark_origin()
    sys.exit(main())
