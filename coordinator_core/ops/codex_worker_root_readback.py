"""coordinator_core.ops.codex_worker_root_readback -- read-only readback of the plugin root a codex worker would get.

Registers the warm op `codex.worker_root_readback`. It composes the same child env a workflow codex launch composes
(`headless_agents.compose_launch_env`) and runs `codex_spawn_env.select_plugin_root` on it, the pure selection
`project_core_skills` runs before any seeding or record write. It writes no file and spawns no process.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Optional

from coordinator_core.ipc import register_op

OP_KEY = "codex.worker_root_readback"

_SCHEMA = {
    "type": "object",
    "properties": {
        "pinned_root": {
            "type": "string",
            "description": "The fire's pinned plugin content root, as a launch passes it to shape_codex_child; default none.",
        },
    },
    "additionalProperties": False,
}


def _structured(trail: tuple[str, ...]) -> list[dict[str, str]]:
    """Each `<rung>|<root>|<outcome>` trail line as {rung, root, outcome, reason}; `reason` is set on `rejected:`/`error:`."""
    out = []
    for line in trail:
        rung, _, rest = line.partition("|")
        root, _, outcome = rest.partition("|")
        kind, _, reason = outcome.partition(":")
        out.append({"rung": rung, "root": root, "outcome": kind, "reason": reason})
    return out


def readback(
    pinned_root: Optional[str] = None, child_env: Optional[Mapping[str, str]] = None,
    repo_root: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Return {ok, root, rung, status, reason, detail, candidates, trail, pinned_root, child_claude_plugin_root}.

    `ok` is True when a launch would project this root; `child_claude_plugin_root` is then the CLAUDE_PLUGIN_ROOT
    `_record_projection` sets, else None (the launch removes the key). A refusal carries the launch's SkillsProjection
    `status` and `reason`. `child_env` defaults to the composed codex launch env. `repo_root` is the repo the launch
    runs in (its `writable_root`): registry records are applied to it as the launch applies them; None admits only
    user-scope records."""
    from coordinator_core.codex_runner.codex_spawn_env import SkillsProjection, select_plugin_root

    if child_env is None:
        from coordinator_core.ops.workflow_fire.headless_agents import compose_launch_env

        child_env = compose_launch_env("codex")
    pin = Path(pinned_root) if pinned_root else None
    try:
        chosen = select_plugin_root(child_env, pin, repo_root)
    except Exception as exc:  # noqa: BLE001 - a resolver fault is the launch's plugin-root-missing refusal
        chosen = SkillsProjection("unavailable", "plugin-root-missing", f"plugin root resolution failed: {exc}")
    base: dict[str, Any] = {"pinned_root": str(pin) if pin else ""}
    if isinstance(chosen, SkillsProjection):
        return {
            **base, "ok": False, "root": chosen.root, "rung": chosen.rung, "status": chosen.status,
            "reason": chosen.reason, "detail": chosen.detail, "candidates": _structured(chosen.candidates),
            "trail": list(chosen.candidates), "child_claude_plugin_root": None,
        }
    root, rung, trail = chosen
    return {
        **base, "ok": True, "root": root, "rung": rung, "status": "projected", "reason": "", "detail": "",
        "candidates": _structured(trail), "trail": list(trail), "child_claude_plugin_root": root,
    }


@register_op(OP_KEY, params_schema=_SCHEMA)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "codex.worker_root_readback": optional param `pinned_root` (a fire's pinned content root).

    The resolved repo (`--repo`, else the cwd) is the repo_root the registry records are matched against.

    Returns {"ok": bool, "root": str, "rung": str, "status": str, "reason": str, "detail": str, "candidates": [{"rung", "root",
    "outcome", "reason"}] (each rejected or deferred candidate with its reason; a `plugins/cache` breadcrumb is `deferred`
    while a configured checkout is selected), "trail": [str], "pinned_root": str,
    "child_claude_plugin_root": str|None}: the root the launch's `_select_root` ladder picks on the composed codex child
    env and the CLAUDE_PLUGIN_ROOT it would set. A refusal returns the launch's SkillsProjection status and reason with
    `ok` False. Writes nothing and spawns nothing; seeder pin verification is not run.
    """
    pinned = (params or {}).get("pinned_root")
    return readback(
        pinned if isinstance(pinned, str) and pinned.strip() else None,
        repo_root=repo_root if repo_root is not None else Path.cwd(),
    )
