"""
coordinator_core.hooks.ue_knowledge_distrust -- SessionStart(startup|clear|compact)
UE-project detection + knowledge-distrust banner + per-project plugin-gating
auto-bootstrap (Port of: ue-knowledge-distrust.sh, DoE e91827a7, 2026-07-20,
W4b bash-to-python-migration cohort).

Disposition: naked-Python DIRECT PORT (recipe section 2.5:
C:/coordinator-content-repo/scratch/subagent-sandbox/bash-to-python-migration/W4a-sessionstart-recipe.md).

Ported behavior, in order:
  1. `ue_project_detection.ue_evidence(cwd)`: the declaration, else a root ".uproject".
     Silent (empty banner, no stderr) for any other repo.
  2. Per-project plugin-gating auto-bootstrap: reads "<cwd>/.claude/settings.json"
     natively (no jq subprocess) and decides one of three outcomes:
       a. explicit enabledPlugins["holodeck-control@claude-unreal-holodeck"] == false
          -> SKIP with a warning (user deliberately opted out; do not overwrite).
       b. settings.json missing, unreadable/malformed, or the override key is
          not literally true -> write/merge the UE plugin override natively
          (see `_run_bootstrap`; C5 retired the bash `claude-ue-bootstrap.sh`
          subprocess spawn on this session-hot-path -- the write/merge logic
          it performed now lives directly in this module, no bash/jq/node
          dependency of any kind).
       c. override already true -> no action, no message (falls through both
          branches, mirroring the bash elif chain where no branch fires).
  3. UE PROJECT DETECTED banner -- emitted for every Unreal repo
     (unconditional on the bootstrap outcome). Held to the agent-facing
     message register (docs/wiki/guard-messaging.md, Register); no golden
     artifact pins its wording, only test_ue_knowledge_distrust_message_text.py.

INTENTIONAL DIVERGENCE from the bash oracle (flagged per recipe section 2.5,
"same divergence class as section 2.3"): the bash oracle's jq-ABSENT /
node-ABSENT branches (jq AND node both missing from PATH while settings.json
already exists -> hard failure, no merge possible) have NO equivalent here.
Python's stdlib json module has no external-tool dependency, so that
precondition can never occur in the port -- it is correctly and permanently
unreachable, not silently dropped.

Called IN-PROCESS by the thin DoE SessionStart stub
(coordinator/hooks/scripts/ue-knowledge-distrust.py), mirroring
coordinator_reminder.render_reminder / example_retrieval_repo_detect.detect_banner's
direct-import shape -- no IPC round trip, no register_op().

Spec backlink: C:/coordinator-content-repo/scratch/subagent-sandbox/bash-to-python-migration/W4a-sessionstart-recipe.md section 2.5
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import NamedTuple, Optional

from coordinator_core.ue_project_detection import root_uprojects, ue_evidence

_OVERRIDE_KEY = "holodeck-control@claude-unreal-holodeck"

_BOOTSTRAP_KEYS = (
    "holodeck-control@claude-unreal-holodeck",
    "holodeck@claude-unreal-holodeck",
    "game-dev@claude-unreal-holodeck",
    "project-rag@project-rag",
    "project-rag-ue-addon@project-rag-ue-addon",
)


def _bootstrap_keys() -> tuple[str, ...]:
    """`_BOOTSTRAP_KEYS`, plus the `game-dev` key of the registered coordinator marketplace when it ships one."""
    try:
        from coordinator_core._settings_home import claude_config_dir
        from coordinator_core.install.hook_plane_verdict import registered_coordinator_plugin_key

        key = registered_coordinator_plugin_key(claude_config_dir(), "game-dev")
    except Exception:  # noqa: BLE001
        key = None
    return (*_BOOTSTRAP_KEYS, key) if key else _BOOTSTRAP_KEYS


_RAG_PLUGIN = "project-rag"
_RAG_ADDON_PLUGIN = "project-rag-ue-addon"

_RAG_LOOKUP_SENTENCE = (
    " Before using any UE type, macro or function, look it up via "
    "project-rag symbol lookup or validate_ue_api (the "
    "project-rag server instructions list the rest). Report a corpus gap, never guess."
)


def _plugin_installed_for(records: object, cwd: str) -> bool:
    """True when an installed_plugins.json record list applies to `cwd`: a
    user-scope record, or a project/local record whose projectPath is `cwd`."""
    if not isinstance(records, list):
        return False
    here = os.path.normcase(os.path.abspath(cwd))
    for rec in records:
        if not isinstance(rec, dict):
            continue
        project_path = rec.get("projectPath")
        if rec.get("scope") in (None, "user") or not isinstance(project_path, str):
            return True
        if os.path.normcase(os.path.abspath(project_path)) == here:
            return True
    return False


def rag_ue_addon_installed(cwd: str, config_dir: Optional[Path] = None) -> bool:
    """True only when BOTH example-retrieval-repo and example-retrieval-repo-ue-addon are installed
    for `cwd` per the harness's installed_plugins.json and neither is
    explicitly disabled in "<cwd>/.claude/settings.json". Fail-closed: any
    unreadable or malformed state reads as not installed."""
    try:
        if config_dir is None:
            from coordinator_core._settings_home import claude_config_dir

            config_dir = claude_config_dir()
        data = json.loads((Path(config_dir) / "plugins" / "installed_plugins.json").read_text(encoding="utf-8"))
        plugins = data.get("plugins") if isinstance(data, dict) else None
        if not isinstance(plugins, dict):
            return False
        installed: dict[str, str] = {}
        for key, records in plugins.items():
            name = str(key).split("@", 1)[0]
            if name in (_RAG_PLUGIN, _RAG_ADDON_PLUGIN) and _plugin_installed_for(records, cwd):
                installed[name] = str(key)
        if len(installed) != 2:
            return False
        try:
            project = json.loads((Path(cwd) / ".claude" / "settings.json").read_text(encoding="utf-8"))
            enabled = project.get("enabledPlugins") if isinstance(project, dict) else None
        except (OSError, json.JSONDecodeError):
            enabled = None
        if isinstance(enabled, dict) and any(enabled.get(key) is False for key in installed.values()):
            return False
        return True
    except Exception:  # noqa: BLE001
        return False


class DistrustResult(NamedTuple):

    banner: str  # UE PROJECT DETECTED heredoc text, or "" when not an Unreal repo
    stderr_lines: list[str]


def _read_override_value(settings_path: Path) -> tuple[bool, Optional[bool]]:
    if not settings_path.is_file():
        return False, None
    try:
        data = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return True, None
    if not isinstance(data, dict):
        return True, None
    plugins = data.get("enabledPlugins")
    if not isinstance(plugins, dict):
        return True, None
    value = plugins.get(_OVERRIDE_KEY)
    if isinstance(value, bool):
        return True, value
    return True, None


def _run_bootstrap(plugin_root: str, cwd: str) -> tuple[bool, str]:
    """Port of: claude-ue-bootstrap.sh (DoE 4518ca1a, 2026-07-21)'s
    settings.json write/merge logic (C5: retires the bash
    `["bash", script, cwd]` subprocess spawn this session-hot-path hook
    used to make -- no bash, jq, or node dependency of any kind remains).

    `plugin_root` is kept in the signature for call-site compatibility with
    the pre-port shape (it previously located
    "<plugin_root>/bin/claude-ue-bootstrap.sh"); the write/merge logic now
    lives directly here, so it is unused.

    Mirrors the bash oracle's two paths:
      - No existing "<cwd>/.claude/settings.json": write it fresh with all
        `_bootstrap_keys()` set true (oracle's here-doc fast path).
      - Existing settings.json: merge `_bootstrap_keys()` into its
        "enabledPlugins" object, preserving every other key untouched
        (oracle's jq/node merge path -- `. * $new` / shallow key-assignment).
        A no-op (message only, no write) when every key is already true
        (oracle's `jq -e '...== true and ...'` short-circuit).

    Returns (ok, message); ok is False on any I/O failure (mkdir/read/write),
    in which case the caller fails open (silent) -- matches the bash oracle,
    which never checked the bootstrap script's own exit code from the
    session hook's perspective (only this function's own success/failure
    gates whether `message` is treated as a real status line).
    """
    del plugin_root
    project_dir = Path(cwd)
    claude_dir = project_dir / ".claude"
    settings_path = claude_dir / "settings.json"

    try:
        claude_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return False, f"ERROR: could not create {claude_dir}: {exc}"

    keys = _bootstrap_keys()
    if not settings_path.is_file():
        data = {"enabledPlugins": {key: True for key in keys}}
        tmp_path = settings_path.with_name(f"{settings_path.name}.tmp.{os.getpid()}")
        try:
            tmp_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
            os.replace(tmp_path, settings_path)
        except OSError as exc:
            return False, f"ERROR: could not write {settings_path}: {exc}"
        finally:
            tmp_path.unlink(missing_ok=True)
        return True, f"wrote UE override to {settings_path} (native python)"

    try:
        raw = settings_path.read_text(encoding="utf-8")
        existing = json.loads(raw) if raw.strip() else {}
    except (OSError, json.JSONDecodeError) as exc:
        return False, f"ERROR: could not read/parse {settings_path}: {exc}"
    if not isinstance(existing, dict):
        return False, f"ERROR: {settings_path} does not contain a JSON object at the top level"

    enabled = existing.get("enabledPlugins")
    if not isinstance(enabled, dict):
        enabled = {}

    if all(enabled.get(key) is True for key in keys):
        return True, f"{settings_path} already carries UE override — no change"

    merged = dict(enabled)
    for key in keys:
        merged[key] = True
    existing["enabledPlugins"] = merged

    tmp_path = settings_path.with_name(f"{settings_path.name}.tmp.{os.getpid()}")
    try:
        tmp_path.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8", newline="\n")
        os.replace(tmp_path, settings_path)
    except OSError as exc:
        return False, f"ERROR: could not write {settings_path}: {exc}"
    finally:
        tmp_path.unlink(missing_ok=True)
    return True, f"merged UE override into {settings_path} (native python)"


def run(cwd: str, plugin_root: str) -> DistrustResult:
    """Full ue-knowledge-distrust.sh port: detect, gate, bootstrap, banner.

    Args:
      cwd: the repo root to judge (bash oracle used "$(pwd)").
      plugin_root: the DoE coordinator plugin root (bash oracle derived this
        from "${BASH_SOURCE[0]}/../.."; the DoE stub passes it explicitly --
        it owns bin/claude-ue-bootstrap.py, not agent-klabauter).
    """
    stderr_lines: list[str] = []

    evidence = ue_evidence(cwd)
    if not evidence:
        return DistrustResult(banner="", stderr_lines=stderr_lines)

    project_name = Path(next(iter(root_uprojects(cwd)), Path(cwd).resolve().name)).stem

    settings_path = Path(cwd) / ".claude" / "settings.json"
    exists, value = _read_override_value(settings_path)

    if exists and value is False:
        stderr_lines.append(
            "UE override SKIPPED — %s explicitly disables UE plugins" % settings_path
        )
        stderr_lines.append(
            "To enable UE plugins in this project, run: <settings-home>/bin/claude-ue-bootstrap %s" % cwd
        )
    elif (not exists) or value is not True:
        _ok, bootstrap_output = _run_bootstrap(plugin_root, cwd)
        if bootstrap_output:
            for line in bootstrap_output.splitlines():
                stderr_lines.append(line)
        stderr_lines.append(
            "UE override written — close and re-open Claude Code to load UE "
            "plugins (current session uses lean defaults)"
        )

    banner = (
        "UE PROJECT DETECTED (%s): UE training data is stale or wrong on "
        "names, signatures, behavior. MCP docs are ground truth; "
        "use quick_ue_lookup first.\n"
    ) % project_name
    if rag_ue_addon_installed(cwd):
        banner = banner.rstrip("\n") + _RAG_LOOKUP_SENTENCE + "\n"

    return DistrustResult(banner=banner, stderr_lines=stderr_lines)
