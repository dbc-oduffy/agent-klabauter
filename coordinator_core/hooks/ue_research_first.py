"""coordinator_core.hooks.ue_research_first -- SessionStart / UserPromptSubmit advisory
serving example-game-repo-control's research-first nag from the warm engine.

The nag text and the Unreal-repo rule belong to the plugin: this op loads the plugin's
``ue_research_first_lib`` by path under a private module name (cached on the mtime of the lib and
the two siblings it loads by path) and calls only ``NAG_TEXT`` and ``is_ue_project``. Every input
comes from the forwarded ``payload["env"]``, never this process's ``os.environ``. Advisory only:
any failure, a disabled or absent plugin, or a non-Unreal root returns no advisory.
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
from typing import Any, Mapping, Optional

from coordinator_core._hook_envelope import no_advisory, payload_of
from coordinator_core.hooks._envelope import context_only
from coordinator_core.hooks._payload import field
from coordinator_core.ipc import register_op

GENERATES: list = []

PLUGIN_NAME = "holodeck-control"
PLUGIN_KEY = "holodeck-control@claude-unreal-holodeck"
_EVENTS = frozenset({"SessionStart", "UserPromptSubmit"})
_LIB_REL = ("hooks", "scripts", "ue_research_first_lib.py")
_SIBLINGS = ("subagent_ue_banner.py", "ue_job_shapes.py")
_PRIVATE_NAME = "_agent_klabauter_example_game_repo_ue_research_first_lib"

EDITOR_TOOLS_LINE = "To drive a live Unreal editor, use its MCP control tools before writing your own script."

_cache: dict[str, tuple[tuple, Any]] = {}


def _claude_home(env: Mapping[str, Any]) -> Optional[Path]:
    override = env.get("CLAUDE_HOME")
    if override:
        return Path(str(override))
    home = env.get("HOME") or env.get("USERPROFILE")
    return Path(str(home)) / ".claude" if home else None


def _plugin_enabled(home: Path) -> bool:
    try:
        settings = json.loads((home / "settings.json").read_text(encoding="utf-8"))
        return settings["enabledPlugins"].get(PLUGIN_KEY) is True
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        return False


def _manifest_name(root: Path) -> str:
    try:
        name = json.loads((root / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8")).get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    except (OSError, ValueError, AttributeError):
        pass
    return root.name


def _lib_path(home: Path) -> Optional[Path]:
    from coordinator_core.ops.dispatch_emit.plugin_review_overlay import installed_plugin_roots

    for root in installed_plugin_roots(home):
        if _manifest_name(root) != PLUGIN_NAME:
            continue
        candidate = root.joinpath(*_LIB_REL)
        if candidate.is_file():
            return candidate
    return None


def _stamp(lib: Path) -> tuple:
    stamp = []
    for path in (lib, *(lib.parent / name for name in _SIBLINGS)):
        try:
            stamp.append(path.stat().st_mtime_ns)
        except OSError:
            stamp.append(None)
    return (str(lib), *stamp)


def _load_lib(lib: Path) -> Any:
    """The plugin lib module, reloaded only when the lib or a sibling it loads changes."""
    stamp = _stamp(lib)
    hit = _cache.get(stamp[0])
    if hit is not None and hit[0] == stamp:
        return hit[1]
    spec = importlib.util.spec_from_file_location(_PRIVATE_NAME, lib)
    if spec is None or spec.loader is None:
        raise ImportError(str(lib))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _cache[stamp[0]] = (stamp, module)
    return module


def _with_first_line(nag_text: str) -> str:
    """The plugin nag with the use-example-game-repo-control-first line appended once."""
    from coordinator_core.ops.dispatch_emit.ue_engine_facts import EXAMPLE_GAME_REPO_FIRST_LINE

    if EXAMPLE_GAME_REPO_FIRST_LINE in nag_text:
        return nag_text
    return f"{nag_text}\n{EDITOR_TOOLS_LINE}"


@register_op("hooks.holodeck_research_first_nag")
def _handler(params: dict, repo_root=None) -> dict:
    """Return the plugin's research-first nag for SessionStart/UserPromptSubmit in an Unreal repo
    with example-game-repo-control enabled; ``no_advisory()`` otherwise and on any failure."""
    payload = payload_of(params)
    try:
        event = field(payload, "hook_event_name")
        if event not in _EVENTS:
            return no_advisory()
        env = payload.get("env")
        if not isinstance(env, Mapping):
            env = {}
        if env.get("HOLODECK_HOOK_UE_RESEARCH_FIRST_DISABLED") == "1":
            return no_advisory()
        root = str(env.get("CLAUDE_PROJECT_DIR") or field(payload, "cwd") or "")
        home = _claude_home(env)
        if not root or home is None or not _plugin_enabled(home):
            return no_advisory()
        lib_path = _lib_path(home)
        if lib_path is None:
            return no_advisory()
        lib = _load_lib(lib_path)
        if lib.is_ue_project(root):
            return context_only(event, _with_first_line(lib.NAG_TEXT))
        return no_advisory()
    except KeyboardInterrupt:
        raise
    except BaseException:  # plugin code may call sys.exit(); the warm engine must survive it
        return no_advisory()
