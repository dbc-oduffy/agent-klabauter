"""muse writer: a fixed key set merged into <muse home>/settings.json, every other key kept.

apply() sets each REQUIRED key path and writes only when a value differs, atomically, under
`settings.json.lock` (O_EXCL create plus an advisory lock; a held lock skips with a note and writes
nothing). A missing file starts as {"schema_version": 1}. A file that is unreadable, not a JSON
object, or holds a non-object where a key path needs one is reported malformed and left
byte-identical. It also installs one owned SessionStart and SessionEnd hook handler that runs
session.host_session_registry for provider muse, one SessionStart handler that starts the per-session
persistent status row (muse-coordinator.py --status-row-start), and one PreToolUse and PostToolUse handler
scoped to the `workflow` tool that runs muse-coordinator.py --workflow-hook, and one PreToolUse handler
on the edit and shell tools that runs unimatrix-host-guard.py --host muse, keeping every foreign
handler. It also writes the saved native workflow coordinator-engine-run.js under the directory muse reads
saved workflows from ($XDG_CONFIG_HOME or ~/.config, then muse/workflows; MUSE_HOME is ignored there).
uninstall() removes every owned handler, the saved workflow and the managed instruction block, and keeps
everything personal. When a catalog root
resolves it also merges one delimited managed block naming that root into <muse home>/AGENTS.md,
every byte outside the block kept. verify() lists the key paths that are missing or wrong. Works
with no muse binary on the box: the home comes from host_registry.
"""
from __future__ import annotations

import contextlib
import json
import os
import shlex
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, NamedTuple, Optional

from coordinator_core.agent_pipe import model_tiers
from coordinator_core.install import host_install_mistral, host_registry
from coordinator_core.install.host_install_agy import HostInstallRefused
from coordinator_core.install.host_install_grok import _try_lock, _unlock
from coordinator_core.install.write_surface import StaticClause, WriteSurfaceDeclaration, WriteSurfaceEntry

SETTINGS_FILE = "settings.json"
LOCK_FILE = "settings.json.lock"

_MODEL = model_tiers.resolve("muse", model_tiers.FALLBACK_TIER)[1]

# external-constraint: segment names are the muse 1.4.25 settings keys. "auto" is the on value of the
# two run modes. Muse has no per-role effort key: reasoning_effort is the session default and
# model_reasoning_efforts.<model> the per-model value. A key path is a segment tuple because a model
# id carries dots.
REQUIRED: tuple[tuple[tuple[str, ...], Any], ...] = (
    (("contributor_mode_enabled",), False),
    (("permissions", "schema_version"), 1),  # external-constraint: muse 1.4.25 rejects a permissions block without it
    (("permissions", "default_profile"), ":unrestricted"),
    (("local_session_messaging", "enabled"), True),
    (("run", "workflow_trigger_mode"), "auto"),
    (("run", "subagent_delegation_mode"), "auto"),
    (("reasoning_effort",), model_tiers.MUSE_EM_EFFORT),
    (("model_reasoning_efforts", _MODEL), model_tiers.MUSE_EXECUTE_EFFORT),
)

HOOK_EVENTS = ("SessionStart", "SessionEnd")
HOOK_OWNER_MARKERS = ("coordinator_core.session import host_session_registry",
                      "coordinator_core.session import external_registry")  # invariant: the module's old name stays ours

WORKFLOW_HOOK_EVENTS = ("PreToolUse", "PostToolUse")
WORKFLOW_HOOK_MATCHER = "workflow"
WORKFLOW_HOOK_FLAG = "--workflow-hook"
WORKFLOW_HOOK_SCRIPT = "muse-coordinator.py"
GUARD_HOOK_EVENT = "PreToolUse"
# invariant: the muse tool names the guard must intercept (shell, file-edit and spawn tools).
GUARD_HOOK_MATCHER = "bash|write_file|edit_file|apply_patch|spawn_agent|subagent|subagent_spawn|send_session_message|list_peer_sessions"
GUARD_HOOK_SCRIPT = "unimatrix-host-guard.py"
GUARD_HOOK_ARGS = ("--host", "muse")
WORKFLOW_NAME = "coordinator-engine-run"
WORKFLOW_DIR = "workflows"
FOLLOW_RUN_FLAG = "--follow-run"
ROW_HOOK_FLAG = "--status-row-start"
ROW_HOOK_EVENT = "SessionStart"

# external-constraint: a muse launch selects the workflow API v1 host profile by default, and a
# v2-only script (Agent.start/Phase.create) is refused at launch with workflow_api_profile_mismatch,
# so this script uses the v1 module shape: `workflow(host)` and `host.agent`. A v1 child agent is
# still the only process that can read the engine's run state, so it runs one `--follow-run`
# command per step and submits the JSON that command prints.
_WORKFLOW_TEMPLATE = """\
// coordinator-managed: follows the engine run bound to this launch by the muse-coordinator workflow hook
export const meta = {
  name: "coordinator-engine-run",
  phases: [{ key: "engine-run", title: "Engine run" }],
};
const FOLLOW = __FOLLOW__;
const MAX_STEPS = 40;
const SAFE = /^[A-Za-z0-9._-]+$/;
const SCHEMA = {
  type: "object",
  required: ["run_id", "stage", "terminal"],
  properties: { run_id: { type: "string" }, stage: { type: "string" }, terminal: { type: "string" } },
};
export default async function workflow(host) {
  const run = typeof args.engine_run_id === "string" && SAFE.test(args.engine_run_id) ? args.engine_run_id : "unknown";
  const session = typeof args.native_session_id === "string" && SAFE.test(args.native_session_id) ? args.native_session_id : "unknown";
  const stages = [];
  let after = "-";
  let terminal = "";
  let refusal = "";
  for (let step = 0; step < MAX_STEPS && terminal === ""; step++) {
    const command = FOLLOW + " " + session + " " + run + " " + after;
    let seen = null;
    try {
      const result = await host.agent({
        label: "follow-" + step,
        input: "Call the bash tool once with exactly this command and no other tool: " + command +
          "\\nThen submit_result with the JSON line it printed (run_id, stage, terminal) and nothing else.",
        schema: SCHEMA,
      });
      seen = result && result.data ? result.data : null;
    } catch (error) {
      refusal = String(error && error.message ? error.message : error);
      break;
    }
    if (!seen || typeof seen.stage !== "string" || !SAFE.test(seen.stage)) {
      refusal = "follower returned no stage";
      break;
    }
    if (seen.stage !== after) stages.push(seen.stage);
    after = seen.stage;
    terminal = typeof seen.terminal === "string" ? seen.terminal : "";
  }
  return { engine_run_id: run, stages, terminal_outcome: terminal || null, followed_to_end: terminal !== "", refusal: refusal || null };
}
"""


_LAUNCH: dict[str, Any] = {"interpreter": None, "dest": None}


def _interpreter() -> str:
    return _LAUNCH["interpreter"] or sys.executable


@contextlib.contextmanager
def _launch(interpreter: Optional[str], dest: Optional[Path]) -> Iterator[None]:
    """Pin the interpreter and installed script directory every rendered hook command uses for one call."""
    before = dict(_LAUNCH)
    _LAUNCH.update(interpreter=str(interpreter) if interpreter else None, dest=Path(dest) if dest else None)
    try:
        yield
    finally:
        _LAUNCH.update(before)


def follow_command(platform: Optional[str] = None) -> str:
    """The shell command prefix a workflow child runs; the script appends session, run and last-seen stage."""
    script = Path(__file__).resolve().parents[2] / "coordinator" / "bin" / WORKFLOW_HOOK_SCRIPT
    argv = [_interpreter(), str(script), FOLLOW_RUN_FLAG]
    return subprocess.list2cmdline(argv) if (platform or sys.platform) == "win32" else shlex.join(argv)


def workflow_script(platform: Optional[str] = None) -> str:
    """The saved native workflow text, generated from this checkout's interpreter and muse-coordinator.py."""
    return _WORKFLOW_TEMPLATE.replace("__FOLLOW__", json.dumps(follow_command(platform)))

_HOOK_CODE = (
    "import io,json,os,sys;sys.path.insert(0,{root!r})\n"
    "try:\n d=json.load(sys.stdin)\nexcept Exception:\n d={{}}\n"
    "if isinstance(d,dict):d.setdefault('cwd',os.getcwd())\n"
    "sys.stdin=io.StringIO(json.dumps(d))\n"
    "from coordinator_core.session import host_session_registry as r\n"
    "r.main(['--event',{event!r},'--provider','muse'])"
)

# invariant: the installed registry hook holds the settings-home script directory only; it reads the engine from the registry at run time.
_HOOK_CODE_INSTALLED = (
    "import io,json,os,sys;sys.path.insert(0,{dest!r})\n"
    "from _unimatrix.hook_roots import hook_engine_root as e\n"
    "sys.path.insert(0,str(e({script!r})))\n"
    "try:\n d=json.load(sys.stdin)\nexcept Exception:\n d={{}}\n"
    "if isinstance(d,dict):d.setdefault('cwd',os.getcwd())\n"
    "sys.stdin=io.StringIO(json.dumps(d))\n"
    "from coordinator_core.session import host_session_registry as r\n"
    "r.main(['--event',{event!r},'--provider','muse'])"
)

MCP_WRITTEN = "written"
MCP_CURRENT = "current"
MCP_WOULD_WRITE = "would-write"
MCP_MALFORMED = "malformed"
MCP_SKIPPED = "skipped"

_MISSING = object()


def hook_command(event: str, platform: Optional[str] = None) -> str:
    """The shell command that registers (SessionStart) or unregisters (SessionEnd) a Muse session in
    the engine's host session registry; cwd defaults to the hook's working directory when the payload has none."""
    dest = _LAUNCH["dest"]
    if dest is not None:
        code = _HOOK_CODE_INSTALLED.format(dest=str(dest), script=str(dest / "unimatrix-install.py"), event=event)
    else:
        code = _HOOK_CODE.format(root=str(Path(__file__).resolve().parents[2]), event=event)
    if (platform or sys.platform) == "win32":
        # trap: cmd /c truncates a command line at its first newline, so win32 gets one line.
        return subprocess.list2cmdline([_interpreter(), "-c", f"exec({code!r})"])
    return shlex.join([_interpreter(), "-c", code])


def workflow_hook_command(event: str, platform: Optional[str] = None) -> str:
    """The shell command that binds a native `workflow` tool launch to a real engine run (PreToolUse)
    and records its end (PostToolUse); muse-coordinator.py reads the hook payload from stdin."""
    script = Path(__file__).resolve().parents[2] / "coordinator" / "bin" / WORKFLOW_HOOK_SCRIPT
    argv = [_interpreter(), str(script), WORKFLOW_HOOK_FLAG, event]
    if (platform or sys.platform) == "win32":
        return subprocess.list2cmdline(argv)
    return shlex.join(argv)


def row_hook_command(platform: Optional[str] = None) -> str:
    """The shell command that starts (once per session) the persistent status row; muse-coordinator.py
    reads the hook payload from stdin and returns at once."""
    script = Path(__file__).resolve().parents[2] / "coordinator" / "bin" / WORKFLOW_HOOK_SCRIPT
    argv = [_interpreter(), str(script), ROW_HOOK_FLAG]
    if (platform or sys.platform) == "win32":
        return subprocess.list2cmdline(argv)
    return shlex.join(argv)


def guard_hook_command(platform: Optional[str] = None) -> str:
    """The shell command that runs the host guard on a Muse tool call (PreToolUse): the installed script
    when a script directory is pinned, this checkout's otherwise; the guard reads the payload from stdin."""
    dest = _LAUNCH["dest"]
    script = (dest if dest is not None else Path(__file__).resolve().parents[2] / "coordinator" / "bin") / GUARD_HOOK_SCRIPT
    argv = [_interpreter(), str(script), *GUARD_HOOK_ARGS]
    if (platform or sys.platform) == "win32":
        return subprocess.list2cmdline(argv)
    return shlex.join(argv)


def _command(handler: Any) -> str:
    return str(handler.get("command", "")) if isinstance(handler, dict) else ""


def _command_tokens(command: str) -> list[str]:
    try:
        return [tok.strip("\"'") for tok in shlex.split(command, posix="\\" not in command)]
    except ValueError:
        return [tok.strip("\"'") for tok in command.split()]


def _guard_owned(handler: Any) -> bool:
    command = _command(handler)
    if GUARD_HOOK_SCRIPT not in command:
        return False
    tokens = _command_tokens(command)
    want = list(GUARD_HOOK_ARGS)
    return any(tokens[i:i + len(want)] == want for i in range(max(0, len(tokens) - len(want) + 1)))


def _registry_owned(handler: Any) -> bool:
    command = _command(handler)
    return any(m in command for m in HOOK_OWNER_MARKERS) and "--provider" in command and "muse" in command


def _row_owned(handler: Any) -> bool:
    command = _command(handler)
    return WORKFLOW_HOOK_SCRIPT in command and ROW_HOOK_FLAG in command


def _workflow_owned(handler: Any) -> bool:
    command = _command(handler)
    return WORKFLOW_HOOK_SCRIPT in command and WORKFLOW_HOOK_FLAG in command


class _Spec(NamedTuple):
    label: str
    owned: Callable[[Any], bool]
    matcher: str
    command: str


_ALL_EVENTS = (*HOOK_EVENTS, *WORKFLOW_HOOK_EVENTS)
_OWNERS = (_registry_owned, _row_owned, _workflow_owned, _guard_owned)


def _specs(event: str) -> tuple[_Spec, ...]:
    """The handlers this installer owns for `event`: registry on a session event, the status row beside it
    on SessionStart, the workflow binder on the workflow tool events, the host guard beside it on PreToolUse."""
    if event in WORKFLOW_HOOK_EVENTS:
        specs = (_Spec(f"hooks.{event}", _workflow_owned, WORKFLOW_HOOK_MATCHER, workflow_hook_command(event)),)
        if event == GUARD_HOOK_EVENT:
            specs += (_Spec(f"hooks.{event}.host-guard", _guard_owned, GUARD_HOOK_MATCHER, guard_hook_command()),)
        return specs
    specs = (_Spec(f"hooks.{event}", _registry_owned, "", hook_command(event)),)
    if event == ROW_HOOK_EVENT:
        specs += (_Spec(f"hooks.{event}.status-row", _row_owned, "", row_hook_command()),)
    return specs


def _groups(doc: dict[str, Any], event: str) -> Optional[list]:
    hooks = doc.get("hooks", {})
    groups = hooks.get(event, []) if isinstance(hooks, dict) else None
    return groups if isinstance(groups, list) else None


def _spec_current(groups: list, spec: _Spec) -> bool:
    found = [(g, h) for g in groups if isinstance(g, dict) and isinstance(g.get("hooks"), list)
             for h in g["hooks"] if spec.owned(h)]
    return len(found) == 1 and found[0][1].get("command") == spec.command and found[0][0].get("matcher", "") == spec.matcher


def _stale_hooks(doc: dict[str, Any]) -> list[str]:
    """Labels of the owned handlers that are missing, duplicated, edited or wrongly scoped."""
    stale: list[str] = []
    for event in _ALL_EVENTS:
        groups = _groups(doc, event)
        stale.extend(spec.label for spec in _specs(event) if groups is None or not _spec_current(groups, spec))
    return stale


def _without(groups: list, owned: Callable[[Any], bool]) -> list:
    kept = []
    for g in groups:
        if isinstance(g, dict) and isinstance(g.get("hooks"), list) and any(owned(h) for h in g["hooks"]):
            rest = [h for h in g["hooks"] if not owned(h)]
            if rest:
                kept.append({**g, "hooks": rest})
        else:
            kept.append(g)
    return kept


def _merge_hooks(doc: dict[str, Any], notes: list[str]) -> bool:
    """Install each owned handler; True when the doc changed."""
    hooks = doc.get("hooks", {})
    if not isinstance(hooks, dict):
        notes.append("hooks: not an object; left untouched")
        raise _Blocked
    changed = False
    for event in _ALL_EVENTS:
        if _groups(doc, event) is None:
            notes.append(f"hooks.{event}: not a list; left untouched")
            raise _Blocked
        for spec in _specs(event):
            groups = hooks.get(event, [])
            if _spec_current(groups, spec):
                continue
            kept = _without(groups, spec.owned)
            kept.append({"matcher": spec.matcher, "hooks": [{"type": "command", "command": spec.command}]})
            doc.setdefault("hooks", hooks)[event] = kept
            changed = True
    return changed


INSTR_FILE = "AGENTS.md"
INSTR_BEGIN = "<!-- >>> coordinator-managed muse-instructions >>> -->"
INSTR_END = "<!-- <<< coordinator-managed muse-instructions <<< -->"
INSTR_SKIPPED = "skipped"


def render_instruction_block(catalog_root: Path) -> str:
    """The managed AGENTS.md block, newline-terminated: names the selected full catalog root."""
    return host_install_mistral.render_instruction_block(catalog_root, INSTR_BEGIN, INSTR_END)


def default_catalog_root() -> Optional[Path]:
    """The selected full skill catalog root under the resolved content root; None when none resolves."""
    try:
        from coordinator_core.content_root import read_content_root

        raw = read_content_root()
    except Exception:  # noqa: BLE001 - an unresolved root only skips the instruction block
        return None
    if not raw:
        return None
    base = Path(raw)
    return next((c for c in (base / "skills", base / "coordinator" / "skills") if c.is_dir()), None)


_RESOLVE = object()


def _catalog(catalog_root: Any) -> Optional[Path]:
    return default_catalog_root() if catalog_root is _RESOLVE else catalog_root


def _instruction_state(path: Path, catalog_root: Optional[Path], notes: list[str]) -> tuple[str, str, str, Optional[str]]:
    """(status, before, after, current block): status is current, would-write, malformed or skipped."""
    if catalog_root is None:
        return INSTR_SKIPPED, "", "", None
    try:
        text = path.read_bytes().decode("utf-8") if path.exists() else ""
    except (OSError, UnicodeDecodeError) as exc:
        notes.append(f"{path}: unreadable ({exc}); left untouched")
        return MCP_MALFORMED, "", "", None
    before, block, after = host_install_mistral.split_block(text, INSTR_BEGIN, INSTR_END)
    if block is None and (INSTR_BEGIN in text or INSTR_END in text):
        notes.append(f"{path}: managed instruction block is incomplete; left untouched")
        return MCP_MALFORMED, "", "", None
    if block == render_instruction_block(catalog_root):
        return MCP_CURRENT, before, after, block
    return MCP_WOULD_WRITE, text if block is None else before, after, block


def _apply_instructions(path: Path, catalog_root: Optional[Path], check: bool, notes: list[str]) -> str:
    status, before, after, block = _instruction_state(path, catalog_root, notes)
    if status != MCP_WOULD_WRITE or check:
        return status
    wanted = render_instruction_block(catalog_root)
    if block is not None:
        data = before + wanted + after
    else:
        sep = "" if not before else ("\n" if before.endswith("\n") else "\n\n")
        data = before + sep + wanted
    from coordinator_core.install import substrate as _substrate_mod

    blocked = _substrate_mod._refuse_machine_mutation(str(path), what="muse instruction write", check_temp_path=False)
    if blocked:
        raise HostInstallRefused(blocked)
    _atomic_write(path, data.encode("utf-8"))
    return MCP_WRITTEN


def _workflow_state(path: Path, notes: list[str]) -> str:
    """current, would-write or malformed for the installer-owned saved workflow file."""
    try:
        if not path.exists():
            return MCP_WOULD_WRITE
        return MCP_CURRENT if path.read_bytes() == workflow_script().encode("utf-8") else MCP_WOULD_WRITE
    except (OSError, UnicodeDecodeError) as exc:
        notes.append(f"{path}: unreadable ({exc}); left untouched")
        return MCP_MALFORMED


def _apply_workflow(path: Path, check: bool, notes: list[str]) -> str:
    status = _workflow_state(path, notes)
    if status != MCP_WOULD_WRITE or check:
        return status
    from coordinator_core.install import substrate as _substrate_mod

    blocked = _substrate_mod._refuse_machine_mutation(str(path), what="muse workflow write", check_temp_path=False)
    if blocked:
        raise HostInstallRefused(blocked)
    _atomic_write(path, workflow_script().encode("utf-8"))
    return MCP_WRITTEN


@dataclass(frozen=True)
class MuseApply:
    """Outcome of one apply(): the settings status and file, the managed instruction block's status and
    file (INSTR_SKIPPED and None when no catalog root resolved), the saved native workflow file's status
    and path, and human-readable notes."""

    mcp: str
    config_path: Path
    notes: tuple[str, ...] = field(default_factory=tuple)
    instructions: str = INSTR_SKIPPED
    instructions_path: Optional[Path] = None
    workflow: str = INSTR_SKIPPED
    workflow_path: Optional[Path] = None

    @property
    def written_paths(self) -> tuple[Path, ...]:
        """Every file this apply wrote (or, under check=True, would write), settings.json first."""
        out = []
        if self.mcp in (MCP_WRITTEN, MCP_WOULD_WRITE):
            out.append(self.config_path)
        if self.instructions in (MCP_WRITTEN, MCP_WOULD_WRITE) and self.instructions_path is not None:
            out.append(self.instructions_path)
        if self.workflow in (MCP_WRITTEN, MCP_WOULD_WRITE) and self.workflow_path is not None:
            out.append(self.workflow_path)
        return tuple(out)


def workflow_file(home: Optional[Path] = None, env: Optional[Mapping[str, str]] = None) -> Path:
    """Where muse reads the saved workflow: $XDG_CONFIG_HOME, else <home>/.config, then muse/workflows.
    MUSE_HOME does not move it (muse 1.4.25 `workflows save --scope user` writes here)."""
    env = os.environ if env is None else env
    base = Path(env["XDG_CONFIG_HOME"]) if env.get("XDG_CONFIG_HOME") else (Path(home) if home is not None else Path.home()) / ".config"
    return base / "muse" / WORKFLOW_DIR / f"{WORKFLOW_NAME}.js"


def dotted(key_path: tuple[str, ...]) -> str:
    """A key path as the dotted name reported to the operator."""
    return ".".join(key_path)


def settings_path(
    home: Optional[Path] = None, env: Optional[Mapping[str, str]] = None, platform: Optional[str] = None
) -> Path:
    """<muse home>/settings.json; `home` is the user home unless MUSE_HOME is set in env."""
    env = os.environ if env is None else env
    plat = platform or sys.platform
    spec = host_registry.spec("muse")
    if home is not None and not (spec.home_env and env.get(spec.home_env)):
        muse_dir = Path(home) / spec.home_default
    else:
        muse_dir = host_registry.home(spec, env, plat)
    return muse_dir / SETTINGS_FILE


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _read(path: Path, notes: list[str]) -> Optional[dict[str, Any]]:
    """The settings object ({"schema_version": 1} when absent or blank), or None (note appended)."""
    if not path.exists():
        return {"schema_version": 1}
    try:
        raw = path.read_bytes()
        if not raw.strip():
            return {"schema_version": 1}
        doc = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        notes.append(f"{path}: unreadable or not valid JSON ({exc}); left untouched")
        return None
    if not isinstance(doc, dict):
        notes.append(f"{path}: top level is not an object; left untouched")
        return None
    return doc


def _get(doc: dict[str, Any], key_path: tuple[str, ...]) -> Any:
    node: Any = doc
    for seg in key_path:
        if not isinstance(node, dict) or seg not in node:
            return _MISSING
        node = node[seg]
    return node


def _merge(doc: dict[str, Any], notes: list[str]) -> bool:
    """Set every REQUIRED key path in doc; True when a value changed, _Blocked when a parent is not an object."""
    plan: list[tuple[tuple[str, ...], Any]] = []
    # MCP preseed can create settings before the host installer runs. Muse
    # requires a root schema version even when permissions already has one.
    if "schema_version" not in doc:
        plan.append((("schema_version",), 1))
    for key_path, value in REQUIRED:
        node: Any = doc
        for seg in key_path[:-1]:
            if not isinstance(node, dict):
                break
            node = node.get(seg, {})
        if not isinstance(node, dict):
            notes.append(f"{dotted(key_path)}: a parent key is not an object; left untouched")
            raise _Blocked
        current = _get(doc, key_path)
        if current is _MISSING or current != value or type(current) is not type(value):
            plan.append((key_path, value))
    for key_path, value in plan:
        node = doc
        for seg in key_path[:-1]:
            node = node.setdefault(seg, {})
        node[key_path[-1]] = value
    return _merge_hooks(doc, notes) or bool(plan)


class _Blocked(Exception):
    pass


def _render(doc: dict[str, Any]) -> bytes:
    return (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def apply(
    home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    check: bool = False,
    platform: Optional[str] = None,
    catalog_root: Any = _RESOLVE,
    interpreter: Optional[str] = None,
    dest: Optional[Path] = None,
) -> MuseApply:
    """Merge REQUIRED into muse's settings.json and the managed instruction block naming `catalog_root`
    into <muse home>/AGENTS.md; check=True writes nothing. Left unset, catalog_root resolves from the
    content root; None skips the block. `interpreter` is the Python every rendered hook command runs
    (default: this process's); `dest` is the installed script directory, which makes the registry hook
    resolve the engine from the registry at run time instead of naming this checkout."""
    with _launch(interpreter, dest):
        result = _apply_settings(home, env, check, platform)
        notes: list[str] = list(result.notes)
        instr_path = result.config_path.parent / INSTR_FILE
        root = _catalog(catalog_root)
        status = _apply_instructions(instr_path, root, check, notes)
        workflow_path = workflow_file(home, env)
        workflow = _apply_workflow(workflow_path, check, notes)
    return MuseApply(result.mcp, result.config_path, tuple(notes), status,
                     instr_path if root is not None else None, workflow, workflow_path)


def _apply_settings(
    home: Optional[Path], env: Optional[Mapping[str, str]], check: bool, platform: Optional[str],
) -> MuseApply:
    path = settings_path(home, env, platform)
    notes: list[str] = []
    doc = _read(path, notes)
    if doc is None:
        return MuseApply(MCP_MALFORMED, path, tuple(notes))
    try:
        changed = _merge(doc, notes)
    except _Blocked:
        return MuseApply(MCP_MALFORMED, path, tuple(notes))
    if not changed:
        return MuseApply(MCP_CURRENT, path, tuple(notes))
    if check:
        return MuseApply(MCP_WOULD_WRITE, path, tuple(notes))

    from coordinator_core.install import substrate as _substrate_mod

    # Trap: muse's own state dir, outside the install territory, so the machine-mutation switch
    # must reach it before the lock is created; temp paths are allowed (tests root home in tmp_path).
    blocked = _substrate_mod._refuse_machine_mutation(str(path), what="muse settings write", check_temp_path=False)
    if blocked:
        raise HostInstallRefused(blocked)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.parent / LOCK_FILE
    created = False
    try:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o644)
            created = True
        except FileExistsError:
            fd = os.open(lock, os.O_RDWR)
    except OSError as exc:
        notes.append(f"deferred: cannot take {lock} ({exc}); {SETTINGS_FILE} not written")
        return MuseApply(MCP_SKIPPED, path, tuple(notes))
    if not _try_lock(fd):
        os.close(fd)
        if created:
            lock.unlink(missing_ok=True)
        notes.append(f"deferred: {lock} is held; {SETTINGS_FILE} not written (rerun setup to retry)")
        return MuseApply(MCP_SKIPPED, path, tuple(notes))
    try:
        # Re-read under the lock: a writer that held it before us may have changed the file.
        notes_locked: list[str] = []
        doc = _read(path, notes_locked)
        if doc is None:
            return MuseApply(MCP_MALFORMED, path, tuple(notes + notes_locked))
        try:
            changed = _merge(doc, notes_locked)
        except _Blocked:
            return MuseApply(MCP_MALFORMED, path, tuple(notes + notes_locked))
        if not changed:
            return MuseApply(MCP_CURRENT, path, tuple(notes))
        data = _render(doc)
        if path.exists() and path.read_bytes() == data:
            return MuseApply(MCP_CURRENT, path, tuple(notes))
        _atomic_write(path, data)
    finally:
        _unlock(fd)
        os.close(fd)
        # Trap: unlinking a lock another process has already opened lets a third writer create a fresh
        # lock and enter alongside it; _atomic_write keeps the file whole, a lost merge is redone next run.
        if created:
            lock.unlink(missing_ok=True)
    return MuseApply(MCP_WRITTEN, path, tuple(notes))


def uninstall(home: Optional[Path] = None, env: Optional[Mapping[str, str]] = None,
              platform: Optional[str] = None) -> tuple[str, ...]:
    """Remove every installer-owned artifact and return the paths changed: the owned hook handlers (registry,
    status row, workflow binder), the saved workflow file and the managed AGENTS.md block. Personal hooks,
    workflows, AGENTS.md text and every settings key outside hooks stay byte-identical; an unreadable
    settings file is left alone."""
    from coordinator_core.install import substrate as _substrate_mod

    path = settings_path(home, env, platform)
    changed: list[str] = []
    workflow = workflow_file(home, env)
    instructions = path.parent / INSTR_FILE
    for target in (path, workflow, instructions):
        blocked = _substrate_mod._refuse_machine_mutation(str(target), what="muse uninstall", check_temp_path=False)
        if blocked:
            raise HostInstallRefused(blocked)
    doc = _read(path, []) if path.exists() else None
    hooks = doc.get("hooks") if isinstance(doc, dict) else None
    stripped = False
    if isinstance(hooks, dict):
        for event in list(hooks):
            if isinstance(hooks[event], list):
                kept = hooks[event]
                for owned in _OWNERS:
                    kept = _without(kept, owned)
                if kept != hooks[event]:
                    hooks[event] = kept
                    stripped = True
                if not kept:
                    del hooks[event]
        if stripped:
            if not hooks:
                del doc["hooks"]
            _atomic_write(path, _render(doc))
            changed.append(str(path))
    if workflow.is_file() and workflow.read_bytes().startswith(b"// coordinator-managed:"):
        workflow.unlink()
        changed.append(str(workflow))
    if instructions.is_file():
        try:
            text = instructions.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            return tuple(changed)
        before, block, after = host_install_mistral.split_block(text, INSTR_BEGIN, INSTR_END)
        if block is not None:
            kept = before[:-1] if not after and before.endswith("\n\n") else before
            _atomic_write(instructions, (kept + after).encode("utf-8"))
            changed.append(str(instructions))
    return tuple(changed)


def verify(
    home: Optional[Path] = None, env: Optional[Mapping[str, str]] = None, platform: Optional[str] = None,
    catalog_root: Any = _RESOLVE,
    interpreter: Optional[str] = None,
    dest: Optional[Path] = None,
) -> list[str]:
    """Dotted key paths in REQUIRED that are missing or wrong in settings.json, plus `AGENTS.md` when the
    managed instruction block is stale; an unreadable settings file returns one entry naming the file.
    `interpreter` and `dest` are apply()'s: a hook rendered for another interpreter or script directory is stale."""
    with _launch(interpreter, dest):
        bad = _verify_settings(home, env, platform)
        root = _catalog(catalog_root)
        status = _instruction_state(settings_path(home, env, platform).parent / INSTR_FILE, root, [])[0]
        if status in (MCP_WOULD_WRITE, MCP_MALFORMED):
            bad.append(INSTR_FILE)
        if _workflow_state(workflow_file(home, env), []) != MCP_CURRENT:
            bad.append(f"{WORKFLOW_DIR}/{WORKFLOW_NAME}.js")
    return bad


def _verify_settings(home: Optional[Path], env: Optional[Mapping[str, str]], platform: Optional[str]) -> list[str]:
    path = settings_path(home, env, platform)
    notes: list[str] = []
    doc = _read(path, notes)
    if doc is None:
        return [f"{path}: unreadable or not a JSON object"]
    if not path.exists():
        return [dotted(k) for k, _ in REQUIRED] + [spec.label for event in _ALL_EVENTS for spec in _specs(event)]
    bad: list[str] = []
    if "schema_version" not in doc:
        bad.append("schema_version")
    for key_path, value in REQUIRED:
        got = _get(doc, key_path)
        if got is _MISSING or got != value or type(got) is not type(value):
            bad.append(dotted(key_path))
    bad.extend(_stale_hooks(doc))
    return bad


WRITE_SURFACE = WriteSurfaceDeclaration(
    writer_id="host-install-muse",
    source_module="coordinator_core.install.host_install_muse",
    clauses=(
        StaticClause(
            entries=(
                WriteSurfaceEntry(kind="file-path", path="<home>/.config/muse/settings.json", reason="apply: (under $MUSE_HOME when set) sets the REQUIRED key paths, every other key kept"),
                WriteSurfaceEntry(kind="file-path", path="<home>/.config/muse/AGENTS.md", reason="apply: (under $XDG_CONFIG_HOME/muse when set) merges the managed instruction block naming the catalog root; personal text kept"),
                WriteSurfaceEntry(kind="file-path", path="<home>/.config/muse/workflows/coordinator-engine-run.js", reason="apply: (under $XDG_CONFIG_HOME/muse when set, never $MUSE_HOME) the saved native workflow the PreToolUse hook binds to an engine run; installer-owned"),
                WriteSurfaceEntry(kind="file-path", path="<home>/.config/muse/settings.json.lock", reason="apply: advisory lock held across the write; the file is removed after only when apply created it"),
            ),
        ),
    ),
)
