"""coordinator-install: the install as a script with declared choices.

`--plan` prints every decision as one JSON document and mutates nothing. `--answers` (file or inline
JSON) executes every step deterministically and prints one structured block reporting each step as
RAN, SKIPPED (by answer), INHERITED (already true before this run) or FAILED. `--non-interactive`
takes the declared defaults; `--i-am-agent` hands the agent the full plan to answer in one pass.
`--express` (recommended defaults) and `--custom` (one plain-language question at a time on stdin)
are the human paths and end in the same block.

STEPS is the executable half of `docs/install/agent-install-manifest.json`: each step names the
manifest entries it implements, and `check_manifest_drift` fails on an entry no step implements or a
step that implements nothing without a stated reason.

Stdlib only; runs on macOS, Linux and Windows.

Never imports coordinator_core while steps run: the installer runs before an engine is importable, so
its git calls stay on its own bounded `subprocess.run`. Only `record_concluded`, after the last step,
imports it from the located engine root to stamp the setup_concluded receipt.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.util
import json
import os
import platform
import re
import secrets
import shutil
import tempfile
import types
import subprocess
import threading
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Callable

SCHEMA = "coordinator-install-plan/1"
RAN, SKIPPED, INHERITED, FAILED = "RAN", "SKIPPED", "INHERITED", "FAILED"
BLOCKED = "BLOCKED"  # a launch the OS code-integrity policy refused: the step's work never ran, nothing in it failed

POSTURE_QUESTION = "How do you want the coordinator EM to work with you day to day?"
POSTURE_OPTIONS = {
    "precision": (
        "I want to be consulted often and closely, before things change, not just told after -- "
        "whether that means reviewing diffs and weighing in on refactor mechanics, or simply "
        "wanting to see and approve what's about to change for my users before it ships."
    ),
    "default": (
        "The standard First Officer partnership -- the EM acts on engineering calls autonomously, "
        "surfaces tradeoffs before forks, and expects me to engage on planning and product direction."
    ),
    "substrate-free": (
        "Brief me at milestones, minimize interruptions, surface only ship/product-level gates -- "
        "I don't want engineering detail in my inbox."
    ),
}
POSTURE_WHY = (
    "These three anchors select engagement distance, never technical skill: an operator who "
    "cannot read a diff and never wants to still belongs on precision if they want to be asked "
    "before things change."
)

ORIENTATION = (
    "The first choice is your posture: how closely the EM consults you (precision, default or "
    "substrate-free), asked of you before anything else. "
    "You are installing a collaboration contract, not software. You are the PM: product authority "
    "-- what to build, ship, cut. The EM (your coordinator agent, whichever host runs it) is the engineering manager: how to build it, when "
    "to dispatch, how to review. The EM acts on engineering calls without hand-holding and pushes "
    "back when it disagrees with you. Non-trivial work flows plan, enrich, review, execute, review "
    "rather than straight to code; reviewer personas are available at the cost of minutes; "
    "/workstream-start and /workstream-complete bracket a working session. You do not need to learn "
    "the machinery: brief the EM in plain language and it picks the agents."
)

TOUR = (
    {
        "movement": 2,
        "title": "Make it yours",
        "text": (
            "Your CLAUDE.md is the contract every agent reads before it speaks to you: who decides "
            "what, how you like to be pushed back on, what done means. Editing it is the highest-"
            "leverage change you can make, and it works best done together: describe how you like to "
            "work, the EM proposes wording, you refine it, and the next session reads the result. "
            "Edit the live ~/.claude, not the folder you installed from: the plugin cache is "
            "overwritten on update, and only CLAUDE.md, em-context.md and settings are yours to edit. "
            "Ask three things and write the answers into the CLAUDE.md Owner section: your role, what "
            "this machine is for, and how you like to be spoken to (tone). Offer the one or two "
            "customizations that follow from what the operator said in the orientation, not the "
            "whole menu: rename the reviewer personas (odd spellings such as the Staff Engineer are deliberate "
            "hot-words that summon a reviewer without ambiguity), set the project type so the right "
            "specialists route, or tune the engagement posture chosen above."
        ),
    },
    {
        "movement": 3,
        "title": "Take it for a spin",
        "text": (
            "Start a fresh Claude Code session in a throwaway directory (the install session is rooted "
            "in the clone, which is never a working repo). Pick something small and real, or a scratch "
            "project, and run it through the actual machinery: /workstream-start and ask the EM to orient you; then a tiny plan "
            "(say 'let's plan it' and watch it check the plan against the code and route it to a "
            "reviewer before any code is written); then /review-code on a recent diff; then "
            "/workstream-complete to close the loop. Start at the rung matching the operator's "
            "comfort and narrate why each step happens. For the substrate-free posture, demo a "
            "brief-then-report at a milestone instead of the full ceremony."
        ),
    },
    {
        "movement": 4,
        "title": "Point it at a project",
        "text": (
            "Start a fresh Claude Code session in the repo you choose (the install session is rooted in "
            "the clone). Repo onboarding is opt-in and happens only after the test drive. Ask which repo "
            "to start with. An existing repo: run /coordinator:repo-setup from inside "
            "it. Something new: run /coordinator:new-project. If the test drive already ran in one "
            "repo, confirm that repo and set it up rather than asking again. End the tour by "
            "recording orientation_completed."
        ),
    },
)

STATUS_LINE_SLOT = "statusline"
_RETIRED_STATUS_LINE_LAUNCHER = "statusline-launch.py"
# invariant: quote-, `$`- and root-free, so one git-synced settings.json value runs on every box.
SETTINGS_DIR_NAME = ".agent-coordinator-settings"
LEGACY_SETTINGS_DIR_NAME = ".coordinator-claude-settings"
STATUS_LINE_CMD = f"~/{SETTINGS_DIR_NAME}/bin/{STATUS_LINE_SLOT}"


_LEGACY_FALLBACK_WARNED: set[str] = set()


def _python() -> str:
    """A console python for a child process (lib/python_interp), never a forwarder exe."""
    lib_dir = str(plugin_root() / "bin" / "lib")
    if lib_dir not in sys.path:
        sys.path.append(lib_dir)
    from python_interp import resolve_console_python

    return resolve_console_python() or sys.executable


def default_settings_home(base: Path) -> Path:
    """`<base>/.agent-coordinator-settings` if it exists, else the legacy directory if it exists, else the new one.

    The legacy-only fallback keeps an unmigrated box available and prints one stderr line per process per base;
    `migrate_legacy_settings_home` moves the box to the new name."""
    new = base / SETTINGS_DIR_NAME
    if new.exists():
        return new
    legacy = base / LEGACY_SETTINGS_DIR_NAME
    if legacy.exists():
        if str(legacy) not in _LEGACY_FALLBACK_WARNED:
            _LEGACY_FALLBACK_WARNED.add(str(legacy))
            print(f"coordinator: settings home is still the legacy {legacy}; "
                  f"run coordinator-install to migrate it to {new}", file=sys.stderr)
        return legacy
    return new


def migrate_legacy_settings_home(base: Path) -> dict:
    """Mirror of `coordinator_core._settings_home.migrate_legacy_settings_home` (the installer never imports coordinator_core).

    Returns `{state, action, retired_to}`: legacy-only renames to the new name and links the legacy name to it;
    both-present (an empty new dir is removed first, taking the legacy-only path) renames the real legacy dir to `<legacy>.retired-<UTC ts>` and links; a link or absent legacy is a no-op."""
    from datetime import datetime, timezone

    new = base / SETTINGS_DIR_NAME
    legacy = base / LEGACY_SETTINGS_DIR_NAME
    result: dict = {"state": "new-only", "action": "none", "retired_to": None}
    if not os.path.lexists(legacy):
        if not os.path.lexists(new):
            result["state"] = "absent"
        return result
    isjunction = getattr(os.path, "isjunction", None)
    if legacy.is_symlink() or (isjunction and isjunction(str(legacy))):
        result["state"] = "legacy-link"
        return result
    if not legacy.is_dir():
        result["state"] = "legacy-not-a-directory"
        return result
    if new.is_dir() and not new.is_symlink() and not (isjunction and isjunction(str(new))) and not any(new.iterdir()):
        new.rmdir()
    if not os.path.lexists(new):
        os.rename(legacy, new)
        result.update(state="legacy-only", action="renamed-to-new-and-linked")
    else:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        retired = base / f"{LEGACY_SETTINGS_DIR_NAME}.retired-{stamp}"
        n = 1
        while os.path.lexists(retired):
            n += 1
            retired = base / f"{LEGACY_SETTINGS_DIR_NAME}.retired-{stamp}-{n}"
        os.rename(legacy, retired)
        result.update(state="both-present", action="retired-legacy-and-linked", retired_to=str(retired))
    try:
        if platform.system() == "Windows":
            import _winapi  # type: ignore[import-not-found]
            _winapi.CreateJunction(str(new), str(legacy))
        else:
            os.symlink(SETTINGS_DIR_NAME, str(legacy), target_is_directory=True)
    except (OSError, ImportError, AttributeError) as exc:
        result["link_error"] = str(exc)
    return result


def _migrate_settings_home_step() -> None:
    """Run the migration for the default base, unless COORDINATOR_SETTINGS_HOME names an unrelated override; one loud line per action."""
    base = Path(os.environ.get("CLAUDE_HOME") or Path.home())
    env = os.environ.get("COORDINATOR_SETTINGS_HOME")
    if env:
        norm = os.path.normcase(os.path.normpath(env))
        if norm not in {os.path.normcase(os.path.normpath(str(base / n))) for n in (SETTINGS_DIR_NAME, LEGACY_SETTINGS_DIR_NAME)}:
            return
    try:
        res = migrate_legacy_settings_home(base)
    except OSError as exc:
        print(f"coordinator-install: settings-home migration FAILED: {exc}", file=sys.stderr)
        return
    if res["action"] != "none":
        tail = f"; legacy content kept at {res['retired_to']}" if res["retired_to"] else ""
        print(f"coordinator-install: settings-home {res['state']}: {res['action']} "
              f"({base / LEGACY_SETTINGS_DIR_NAME} -> {base / SETTINGS_DIR_NAME}){tail}", file=sys.stderr)
    if res.get("link_error"):
        print(f"coordinator-install: compat link at {base / LEGACY_SETTINGS_DIR_NAME} FAILED: {res['link_error']}", file=sys.stderr)


def status_line_cmd(config_dir: Path | None = None) -> str:
    """The statusLine command: the `~` form for the default settings home, else the slot's absolute path.

    `config_dir` is accepted for caller compatibility and does not affect the result."""
    default = default_settings_home(Path.home())
    try:
        home_form = settings_home().resolve() == default.resolve()
    except OSError:
        home_form = False
    if home_form:
        return f"~/{default.name}/bin/{STATUS_LINE_SLOT}"
    return (settings_home() / "bin" / STATUS_LINE_SLOT).as_posix()


def _is_status_line_exe(command: str) -> bool:
    """True when `command` is only `bin/statusline.exe` under a coordinator settings home, bare or quoted."""
    exe = command.replace("\\", "/").strip()
    quoted = len(exe) > 1 and exe[0] in "\"'" and exe[-1] == exe[0]
    if quoted:
        quote, exe = exe[0], exe[1:-1]
        if quote in exe:
            return False
    home, separator, name = exe.rpartition("/bin/")
    if not separator or name.lower() != f"{STATUS_LINE_SLOT}.exe":
        return False
    # Unquoted words or operators may be a pipeline; only an exact settings_home() match proves one path.
    one_path = quoted or not any(c.isspace() or c in "|&;<>`\"" for c in exe)
    if one_path and home.rsplit("/", 1)[-1].lower() in (SETTINGS_DIR_NAME, LEGACY_SETTINGS_DIR_NAME):
        return True
    expanded = os.path.expandvars(os.path.expanduser(home))
    return os.path.normcase(os.path.normpath(expanded)) == os.path.normcase(os.path.normpath(str(settings_home())))


def _is_coordinator_status_line(command: str) -> bool:
    """True for the door slot or any older coordinator form, which is replaced in place, never relocated."""
    normalized = command.replace("\\", "/").strip()
    return (normalized.endswith(f"/bin/{STATUS_LINE_SLOT}") or _is_status_line_exe(command)
            or _RETIRED_STATUS_LINE_LAUNCHER in normalized
            or ".coordinator-plugin-root" in normalized
            or ("coordinator" in normalized and "/bin/statusline.py" in normalized))


CONTEXT7_PLUGIN = "context7@claude-plugins-official"
CONTEXT7_MARKETPLACE = "anthropics/claude-plugins-official"
NOTEBOOKLM_NAMES = ("notebooklm-mcp", "gemini-notebook-mcp", "Gemini Notebook MCP")

_MODE_ADAPTATION = {
    "auto": ("extras_on", "Presume the recommended extras and list them at the end as added."),
    "bypass": ("extras_on", "Presume the recommended extras; no mode-switch nudge."),
    "bypassPermissions": ("extras_on", "Presume the recommended extras; no mode-switch nudge."),
    "plan": ("extras_on", "Present the whole plan once, then execute without further prompts."),
    "acceptEdits": ("extras_off", "Ask per change; do not pre-install extras."),
    "default": ("extras_off", "Ask per change; do not pre-install extras."),
}
_NUDGE_MODES = {"plan", "acceptEdits", "default"}


def doctrine_root() -> Path | None:
    """The plugin root a provisioned DoE box records in `<claude_dir>/.coordinator-plugin-root`,
    or None when the breadcrumb is absent, empty or names a missing directory."""
    try:
        text = (claude_dir() / ".coordinator-plugin-root").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return Path(text) if text and Path(text).is_dir() else None


def is_marketplace_cache_root(root: str | Path) -> bool:
    """True when `root` sits under a `plugins/cache` directory (a marketplace plugin copy); compares
    path components, so a Windows and a POSIX path classify alike."""
    parts = [p.lower() for p in Path(root).parts]
    return any(a == "plugins" and b == "cache" for a, b in zip(parts, parts[1:]))


def cache_root_remedy() -> str | None:
    """The exact root to pin `CLAUDE_PLUGIN_ROOT` to when it names a marketplace cache copy and no
    breadcrumb overrides it: the registered DoE tree's `coordinator/`, else this script's own when it
    carries the install manifest; None when neither is found."""
    env = os.environ.get("CLAUDE_PLUGIN_ROOT")
    if not (env and is_marketplace_cache_root(env)) or doctrine_root():
        return None
    tree = doe_tree_from_evidence()
    if tree and (tree / "coordinator").is_dir():
        return str(tree / "coordinator")
    own = Path(__file__).resolve().parents[2]
    return str(own) if manifest_path(own).is_file() else None


def plugin_root_resolution() -> tuple[Path, str]:
    """(root, source) from the three manifest-independent origins: CLAUDE_PLUGIN_ROOT, the DoE
    doctrine breadcrumb, else the clone this script sits in (`engine-clone`). A DoE breadcrumb
    outranks a `CLAUDE_PLUGIN_ROOT` under a marketplace `plugins/cache` path; any other env root wins."""
    env = os.environ.get("CLAUDE_PLUGIN_ROOT")
    if env and not (is_marketplace_cache_root(env) and doctrine_root()):
        return Path(env), "CLAUDE_PLUGIN_ROOT"
    doctrine = doctrine_root()
    if doctrine:
        return doctrine, "doctrine-breadcrumb"
    return Path(__file__).resolve().parents[2], "engine-clone"


def plugin_root_source() -> tuple[Path, str]:
    """(root, where it came from). With `CLAUDE_PLUGIN_ROOT` unset the root is this script's own
    `coordinator/` when it carries the install manifest, else the `coordinator/` of the DoE checkout
    the machine registry names; a DoE box's `.coordinator-plugin-root` breadcrumb wins over both. A
    script copy hosted elsewhere (klabauter) never supplies the manifest. Neither found: the script's `coordinator/`, flagged as manifest-less."""
    env = os.environ.get("CLAUDE_PLUGIN_ROOT")
    doctrine = doctrine_root()
    if env and not (doctrine and is_marketplace_cache_root(env)):
        return Path(env), "CLAUDE_PLUGIN_ROOT"
    if doctrine:
        if env:
            return doctrine, "doctrine breadcrumb (CLAUDE_PLUGIN_ROOT is a plugins/cache copy)"
        return doctrine, "doctrine breadcrumb (CLAUDE_PLUGIN_ROOT unset)"
    own = Path(__file__).resolve().parents[2]
    if manifest_path(own).is_file():
        return own, "script clone (CLAUDE_PLUGIN_ROOT unset)"
    tree = doe_tree_from_evidence() or _manifest_bearing_content_root()
    if tree and manifest_path(tree / "coordinator").is_file():
        return (tree / "coordinator",
                "DoE checkout named by the machine registry (CLAUDE_PLUGIN_ROOT unset)")
    return own, "script clone (CLAUDE_PLUGIN_ROOT unset; no install manifest found there or in a registered DoE checkout)"


def _manifest_bearing_content_root() -> Path | None:
    """A registered `repos.content_root` checkout that carries the install
    manifest under `coordinator/`, with no dev-repo sentinel required; a publish mirror never counts."""
    flat = _registry_flat()
    value = str(flat.get("repos.content_root") or "").strip()
    if value and not _is_registered_publish_mirror(Path(value)) \
            and manifest_path(Path(value) / "coordinator").is_file():
        return Path(value)
    return None


def default_plugin_root_env() -> Path | None:
    """On a DoE box (breadcrumb, `.coordinator-dev-repo` tree, or registered content root) with
    `CLAUDE_PLUGIN_ROOT` unset, export the DoE plugin root so spawned children resolve it too.
    Returns the root exported, else None; an unset env on a non-DoE box stays unset."""
    if os.environ.get("CLAUDE_PLUGIN_ROOT"):
        return None
    root, source = plugin_root_source()
    own_is_doe = source.startswith("script clone (CLAUDE_PLUGIN_ROOT unset)") and is_doe_tree(root.parent)
    if not (source.startswith(("doctrine breadcrumb", "DoE checkout")) or own_is_doe):
        return None
    if not manifest_path(root).is_file():
        return None
    os.environ["CLAUDE_PLUGIN_ROOT"] = str(root)
    return root


ENGINE_TARGETS = ("main", "candidate")


def register_engine(engine_root: str | None, engine_target: str | None) -> list[str]:
    """Write `repos.agent_klabauter` / `engine.target` to the registry on a box with no engine
    yet resolvable; idempotent. Returns the `key=value` pairs asked for. ValueError on a root that
    is not an engine checkout or a target outside `ENGINE_TARGETS`."""
    pairs: dict[str, str] = {}
    if engine_root:
        root = Path(engine_root).expanduser().resolve()
        if not (root / "coordinator_core").is_dir():
            raise ValueError(f"--engine-root {root} holds no coordinator_core/; pass the engine checkout")
        pairs["repos.agent_klabauter"] = str(root)
    if engine_target:
        if engine_target not in ENGINE_TARGETS:
            raise ValueError(f"--engine-target must be one of {', '.join(ENGINE_TARGETS)}, got {engine_target!r}")
        pairs["engine.target"] = engine_target
    if "repos.agent_klabauter" in pairs and pairs["repos.agent_klabauter"] not in sys.path:
        sys.path.insert(0, pairs["repos.agent_klabauter"])
    if pairs:
        from coordinator_core.machine_resolver import registry_set
        for key, value in pairs.items():
            registry_set(key, value)
    return [f"{k}={v}" for k, v in pairs.items()]


def manifest_found() -> bool:
    return manifest_path().is_file()


def plugin_root() -> Path:
    return plugin_root_source()[0]


def settings_home() -> Path:
    base = Path(os.environ.get("CLAUDE_HOME") or Path.home())
    env = os.environ.get("COORDINATOR_SETTINGS_HOME")
    if env:
        stale = os.path.normcase(os.path.normpath(env)) == os.path.normcase(
            os.path.normpath(str(base / LEGACY_SETTINGS_DIR_NAME))
        )
        new = base / SETTINGS_DIR_NAME
        return new if stale and new.exists() else Path(env)
    return default_settings_home(base)


def claude_dir() -> Path:
    """The harness config dir: `CLAUDE_CONFIG_DIR` (as the gauge reads it), else `~/.claude`."""
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    if override:
        return Path(override)
    return Path(os.environ.get("CLAUDE_HOME") or Path.home()) / ".claude"


def _interpreter_meets_311(path: str) -> bool:
    """Whether `path` is Python >= 3.11: the running interpreter answers from
    `sys.version_info` (no spawn); any other path is probed once."""
    if path == sys.executable:
        return sys.version_info[:2] >= (3, 11)
    try:
        proc = subprocess.run(
            [path, "-c", "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)"],
            capture_output=True, timeout=10, creationflags=_no_console(),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _py(script, *args) -> list[str]:
    """argv for running `script` under a real console python >= 3.11 (bin/lib/python_interp), never a forwarder exe.

    Raises OSError when the resolved interpreter is older than 3.11 or none
    resolves: the scripts this installer spawns need 3.11, and handing them the
    PATH `python3` that `resolve_console_python` falls back to (or a forwarder
    `sys.executable`) fails later and quieter than refusing here.
    """
    sys.path.insert(0, str(plugin_root() / "bin" / "lib"))
    try:
        from python_interp import python_argv
        argv = python_argv(str(script), *map(str, args))
    except ImportError:
        argv = None
    finally:
        sys.path.pop(0)
    interpreter = sys.executable
    if argv is None and sys.version_info[:2] >= (3, 11) and interpreter:
        argv = [interpreter, str(script), *map(str, args)]
    if argv is None or not _interpreter_meets_311(argv[0]):
        raise OSError(
            f"no console Python >= 3.11 found to run {script} "
            f"(resolved {argv[0] if argv else None!r}; sys.executable={sys.executable!r})"
        )
    return argv


def manifest_path(root: Path | None = None) -> Path:
    root = root or plugin_root()
    for cand in (root / "docs" / "install" / "agent-install-manifest.json",
                 root / "coordinator" / "docs" / "install" / "agent-install-manifest.json"):
        if cand.is_file():
            return cand
    return root / "docs" / "install" / "agent-install-manifest.json"


def forwarder(name: str) -> str | None:
    """Settings-home forwarder path for `name`, or None when absent."""
    bindir = settings_home() / "bin"
    suffixes = ("", ".exe", ".cmd") if platform.system() != "Windows" else (".exe", ".cmd", "")
    for suffix in suffixes:
        cand = bindir / (name + suffix)
        if cand.is_file():
            return str(cand)
    return None


def _no_console() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


class SpawnFailure(int):
    """Exit code `run` returns when the command never ran to completion (OSError or timeout).

    Compares equal to 127, so existing `rc != 0` callers are unchanged; `isinstance` tells it from a real exit 127.
    """


class LaunchBlocked(SpawnFailure):
    """A launch the OS refused (WinError 4551, or exit 126 with `Permission denied` under Git Bash).

    Smart App Control blocks unsigned forwarder images this way; the command's own work never ran.
    """


LAUNCH_BLOCKED_REMEDY = (
    "Smart App Control blocked an unsigned forwarder: re-run the install and choose forwarder_route=py "
    "(works with Smart App Control on), or turn Smart App Control off for the .exe route, then retry"
)
_WINERROR_CODE_INTEGRITY = 4551


def _launch_class(rc: int, out: str) -> int:
    """`rc` as a LaunchBlocked when `out` shows an exit-126 permission denial, else `rc` unchanged."""
    if rc == 126 and "permission denied" in out.lower():
        return LaunchBlocked(126)
    return rc


def _child_env(**extra: str) -> dict:
    """Environment for a spawned child: UTF-8 console I/O so a cp1252 default never breaks a child's print."""
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8", **extra)
    inherited = env.get("COORDINATOR_SETTINGS_HOME")
    if not inherited:
        env["COORDINATOR_SETTINGS_HOME"] = str(settings_home())
    elif Path(inherited).name == LEGACY_SETTINGS_DIR_NAME:
        env["COORDINATOR_SETTINGS_HOME"] = str(Path(inherited).with_name(SETTINGS_DIR_NAME))
    return env


def _proc_text(proc) -> str:
    """Stripped stdout+stderr of a finished child; a None stream (no capture, killed child) reads as empty."""
    return ((proc.stdout or "") + (proc.stderr or "")).strip()


def run(argv: list[str], timeout: int = 300, *, stdout_only: bool = False) -> tuple[int, str]:
    """(rc, text). `stdout_only` drops stderr from a successful child's text; a failing child keeps both."""
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, creationflags=_no_console(), env=_child_env(), stdin=subprocess.DEVNULL,
        )
    except OSError as exc:
        if getattr(exc, "winerror", None) == _WINERROR_CODE_INTEGRITY:
            return LaunchBlocked(127), f"{type(exc).__name__}: {exc} (blocked by Smart App Control)"
        return SpawnFailure(127), f"{type(exc).__name__}: {exc}"
    except subprocess.TimeoutExpired as exc:
        return SpawnFailure(127), f"{type(exc).__name__}: {exc}"
    out = (proc.stdout or "").strip() if stdout_only and proc.returncode == 0 else _proc_text(proc)
    return _launch_class(proc.returncode, out), out


def run_streaming(argv: list[str], on_line, timeout: int) -> tuple[int, str]:
    """`run`, but each merged stdout/stderr line reaches `on_line` as the child prints it.

    Same (rc, text) contract as `run`: a spawn failure or a timeout is a SpawnFailure(127)."""
    try:
        proc = subprocess.Popen(
            argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace",
            creationflags=_no_console(), env=_child_env(PYTHONUNBUFFERED="1"),
        )
    except OSError as exc:
        if getattr(exc, "winerror", None) == _WINERROR_CODE_INTEGRITY:
            return LaunchBlocked(127), f"{type(exc).__name__}: {exc} (blocked by Smart App Control)"
        return SpawnFailure(127), f"{type(exc).__name__}: {exc}"
    lines: list[str] = []

    def pump() -> None:
        for raw in proc.stdout or ():
            lines.append(raw)
            if raw.strip():
                try:
                    on_line(raw.rstrip())
                except OSError:
                    pass

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    try:
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        proc.kill()
        proc.wait()
        reader.join(5)
        return SpawnFailure(127), f"{type(exc).__name__}: {exc}"
    reader.join(5)
    out = "".join(lines).strip()
    return _launch_class(rc, out), out


def sac_state() -> int | None:
    """Smart App Control state from the registry: 0 off, 1 enforcing, 2 evaluation; None when unreadable."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\CI\Policy") as key:
            value, _ = winreg.QueryValueEx(key, "VerifiedAndReputablePolicyState")
    except (ImportError, OSError):
        return None
    return value if isinstance(value, int) else None


def _is_windows() -> bool:
    return platform.system() == "Windows"


def default_forwarder_route() -> str:
    """`exe` only when Smart App Control reads off; enforcing, evaluation (which can promote itself) and unreadable read `py`."""
    return "exe" if sac_state() == 0 else "py"


# --------------------------------------------------------------------------- decisions


@dataclass(frozen=True)
class Decision:
    id: str
    question: str
    why: str
    options: tuple
    default: object
    level: str  # required | recommended | optional


@dataclass(frozen=True)
class Extra:
    """One optional extra: the questionnaire item and the decision it answers read this one row."""
    id: str  # decision id
    prompt: str
    leaves_out: str  # what answering `n` leaves out
    accept: str
    decline: str
    step: str = ""  # risky step whose consent an accepted answer grants
    presumed: bool = False  # a permission-mode default of `accept` counts as the operator's consent


HANDBRAKE_QUESTION = "Take off the handbrake (YOLO mode)? We recommend yes."
HANDBRAKE_WHY = (
    "yes: the coordinator launchers start every agent program (Claude, Codex, Grok, Agy, Muse, Vibe) with its permission "
    "checks off, so it stops asking before it runs a command. no: auto-approve, which is fine for most people; the program "
    "still asks or refuses when a step looks risky. Vibe has no middle setting and approves everything either way. "
    "A permission flag you type yourself always wins."
)

OPTIONAL_EXTRAS: tuple[Extra, ...] = (
    Extra("track_claude_home", "Git-track the coordinator config home (~/.claude) so your configuration is versioned and backed up locally?",
          "the config home stays untracked: no versioned backup of your configuration, and the identity file has no git repository to sit in.",
          "init", "skip", step="claude_home_repo"),
    Extra("context7", "Install the Context7 plugin (live library documentation for agents)?",
          "agents that verify API claims (docs-checker, executor, staff reviewers) guess instead of reading live library docs.",
          "install", "skip", step="context7", presumed=True),
    Extra("notebooklm", "Use NotebookLM (deep-research Pipeline D)?",
          "deep-research Pipeline D is unavailable; pipelines A-C are unaffected.",
          "install", "skip", presumed=True),
    Extra("status_lines", "Wire the coordinator status line and subagent status line?",
          "no context-window sidecar, so the context-pressure advisory has nothing to read, and subagent rows disappear.",
          "wire", "skip"),
    Extra("forwarder_route", "Use the fast prebuilt .exe forwarders (the .py route is slower but works with Smart App Control on)?",
          "the .py route is used instead: slower (an interpreter start per call) but Smart App Control and UAC stay on.",
          "exe", "py"),
    Extra("codex_runtime", "Enrol Codex on this profile (coordinator hooks and doctrine seeded for the Codex CLI)?",
          "Codex sessions on this machine get no coordinator hooks; the managed global doctrine is still added to a present Codex; Claude is unaffected.",
          "enrol", "skip", step="codex_runtime"),
    Extra("open_claude_home", "Open the coordinator config home (~/.claude) in your file manager?",
          "nothing opens; browse to ~/.claude yourself to edit the identity file (CLAUDE.md).",
          "open", "skip"),
    Extra("agy_runtime", "Enrol the Antigravity (agy) runtime for coordinator sessions?",
          "Agy hooks, plugin, status line and MCP registration are left unchanged.",
          "enrol", "skip", step="agy_runtime"),
    Extra("grok_runtime", "Enrol the Grok runtime for coordinator sessions?",
          "Grok hooks, rules, skills and status line are left unchanged.",
          "enrol", "skip", step="grok_runtime"),
    Extra("muse_runtime", "Enrol the Muse runtime for coordinator sessions?",
          "Muse hooks, status row, skills and doctrine are left unchanged.",
          "enrol", "skip", step="muse_runtime"),
    Extra("vibe_runtime", "Enrol the Mistral Vibe runtime for coordinator sessions?",
          "Vibe receive plugin, hooks, skills and doctrine are left unchanged.",
          "enrol", "skip", step="vibe_runtime"),
)

RUNTIME_HOSTS = {"codex_runtime": "codex", "agy_runtime": "agy", "grok_runtime": "grok",
                 "muse_runtime": "muse", "vibe_runtime": "mistral"}
RUNTIME_STEP_IDS = tuple(RUNTIME_HOSTS)


def extra_prompt(extra_id: str) -> str:
    return next(e.prompt for e in OPTIONAL_EXTRAS if e.id == extra_id)


def detect_profile() -> str:
    """The hook-side machine-profile reader's answer: explicit registry value, else
    `author` when a registered repo carries the dev-repo sentinel. `consumer` when the
    reader cannot be loaded, matching its own fail-open value."""
    scripts = str(plugin_root() / "hooks" / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    try:
        from _machine_profile import machine_profile
    except Exception:
        return "consumer"
    profile = machine_profile()
    if profile == "author" and not _authoring_tree_exists():
        return "consumer"
    return profile


def _authoring_tree_exists() -> bool:
    """True iff the evidence or an existing `repos.*` registry path names a DoE source tree on this box."""
    if doe_tree_from_evidence():
        return True
    return any(is_doe_tree(Path(v)) for k, v in _registry_flat().items()
               if k.startswith("repos.") and isinstance(v, str) and v)


def default_guard_level(profile: str) -> str:
    """`warn` for every profile; `profile` is kept for caller-signature stability."""
    return "warn"


def _profile_default(track: str | None = None) -> str:
    recorded = _registry_flat().get("coordinator.machine_profile")
    if recorded in ("author", "consumer"):
        if track is None:
            present, _, market = _installed_coordinator()
            doctrine = doctrine_root()
            present = present and market != LEGACY_MARKETPLACE
            track = "update" if present or doctrine is not None else "fresh"
        if track in ("update", "repair"):
            return recorded
    return detect_profile()


def _git_user() -> str:
    rc, out = run(["git", "config", "user.name"], timeout=10)
    return out.strip() if rc == 0 else ""


def build_decisions(permission_mode: str | None = None, *, track: str | None = None) -> list[Decision]:
    profile = _profile_default(track)
    extras_on = _MODE_ADAPTATION.get(permission_mode or "", ("extras_on", ""))[0] == "extras_on"
    extra_default = "install" if extras_on else "skip"
    route = [Decision(
        "forwarder_route", extra_prompt("forwarder_route"),
        "The door forwarders are unsigned, so Smart App Control blocks the .exe images. py keeps Smart App Control on and pays an interpreter start per call; exe is fastest. The default follows the Smart App Control state read from the registry.",
        ("py", "exe"), default_forwarder_route(), "recommended",
    )] if _is_windows() else []
    return [
        Decision(
            "posture", POSTURE_QUESTION, POSTURE_WHY,
            tuple(f"{k}: {v}" for k, v in POSTURE_OPTIONS.items()), None, "required",
        ),
        Decision(
            "track_claude_home", extra_prompt("track_claude_home"),
            "The identity file lives in the coordinator config home (~/.claude, shared by every host) and must sit inside a git repository. Creates a local repository only: no remote, no push.",
            ("init", "skip"), "init", "recommended",
        ),
        Decision(
            "orientation",
            "Take the guided tour after install?",
            "The tour explains the EM/PM contract and tailors your CLAUDE.md; it runs in this session.",
            ("tour-now", "later"), "tour-now", "recommended",
        ),
        Decision(
            "operator_name",
            "What name should the coordinator use for you?",
            "The EM addresses you by it and records it in your identity file."
            + (f" Suggestion: {suggested} (git user.name); type it to use it." if (suggested := _git_user()) else ""),
            ("<free text>",), _identity_operator_name(), "required",
        ),
        Decision(
            "owner_profile",
            "In a sentence or two: your role, what this machine is for, and how you like the EM to talk to you?",
            "Rendered into the Owner section of your seeded CLAUDE.md. Blank keeps a placeholder for you and the EM to fill in during the tour.",
            ("<free text>",), "", "optional",
        ),
        Decision("launch_handbrake", HANDBRAKE_QUESTION, HANDBRAKE_WHY, ("no", "yes"), "no", "recommended"),
        Decision(
            "machine_profile",
            "Is this a consumer box or an author box?",
            "Author boxes carry strict guards and fleet machinery; consumer boxes never read or write author fleet state.",
            ("consumer", "author"), profile, "recommended",
        ),
        Decision(
            "guard_level",
            "How strict should non-destructive guards be?",
            "warn is the default: a guard outside the irreversible-act floor never denies and adds at most one advisory line per event; off is silent. Irreversible-act guards stay hard. Change later: machine-local set coordinator.guard_level <level>.",
            ("strict", "warn", "off"), default_guard_level(profile), "recommended",
        ),
        *route,
        Decision(
            "context7", extra_prompt("context7"),
            "Agents that verify API claims (docs-checker, executor, staff reviewers) guess without it. Registers the claude-plugins-official marketplace itself.",
            ("install", "skip"), extra_default, "recommended",
        ),
        Decision(
            "notebooklm", extra_prompt("notebooklm"),
            "Powers deep research; pipelines A-C work without it. The installer only checks that it is registered; install it per its own README.",
            ("install", "skip"), extra_default, "recommended",
        ),
        Decision(
            "status_lines", extra_prompt("status_lines"),
            "The main line is the only producer of the context-window sidecar the context-pressure advisory reads; subagent rows show model, effort and distance to compaction.",
            ("wire", "skip"), "wire", "recommended",
        ),
        Decision(
            "settings_env",
            "Apply the required settings.json env values?",
            "Sets CLAUDE_CODE_ENABLE_TODO_TOOLS (Task tools) and FNM_LOGLEVEL=error (keeps fnm version-switch output off agent stdout) and removes the retired CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS if present. Lands next session.",
            ("apply", "skip"), "apply", "recommended",
        ),
        Decision(
            "hooks_marker",
            "Generate settings.json hooks?",
            "Plugin installs deliver hooks themselves, so auto records INHERITED and generates nothing; create forces generation on a machine without plugin delivery.",
            ("auto", "create", "skip"), "auto", "optional",
        ),
        Decision(
            "coordinator_currency",
            "Write docs/coordinator-currency.yaml into the current repo?",
            "Records which coordinator version this repo was set up against; an untracked file in the current directory. Commit it in a project repo, skip it inside the plugin clone.",
            ("write", "skip"), "skip", "optional",
        ),
        Decision(
            "agy_runtime", extra_prompt("agy_runtime"),
            "enrol seeds the installed Antigravity (agy) CLI with owned hooks, strict-valid agy-plugin, status line, and example-retrieval-repo MCP; no binary is downloaded. Running the install is the consent; skip records the host as an operator skip.",
            ("enrol", "skip"), "enrol", "optional",
        ),
        Decision(
            "grok_runtime", extra_prompt("grok_runtime"),
            "enrol seeds the Grok hooks, rules, skills and status line; a CLI that is absent is staged and enrolled when it appears. Running the install is the consent; skip records the host as an operator skip, and the install still adds the managed global doctrine to a present host.",
            ("enrol", "skip"), "enrol", "optional",
        ),
        Decision(
            "codex_runtime", extra_prompt("codex_runtime"),
            "enrol seeds the Codex hooks and doctrine through unimatrix-install; a CLI that is absent is staged and enrolled when it appears. Running the install is the consent; skip records the host as an operator skip, and the install still adds the managed global doctrine to a present host.",
            ("enrol", "skip"), "enrol", "optional",
        ),
        Decision(
            "muse_runtime", extra_prompt("muse_runtime"),
            "enrol seeds the Muse hooks, status row, skills and doctrine; a CLI that is absent is staged and enrolled when it appears. Running the install is the consent; skip records the host as an operator skip.",
            ("enrol", "skip"), "enrol", "optional",
        ),
        Decision(
            "vibe_runtime", extra_prompt("vibe_runtime"),
            "enrol seeds the Mistral Vibe receive plugin, hooks, skills and doctrine; a CLI that is absent is staged and enrolled when it appears. Running the install is the consent; skip records the host as an operator skip.",
            ("enrol", "skip"), "enrol", "optional",
        ),
        Decision(
            "open_claude_home", extra_prompt("open_claude_home"),
            "Shows you the files that govern your sessions on every host (CLAUDE.md and friends) so you can edit them.",
            ("open", "skip"), "open", "optional",
        ),
    ]


def decision_json(d: Decision) -> dict:
    return {
        "id": d.id, "question": d.question, "why": d.why, "options": list(d.options),
        "default": d.default, "level": d.level,
    }


#: Decisions a step reads beyond its STEP_DECISION entry (the identity/seed steps take the name and profile;
#: the device and engine_setup steps read every runtime host answer; execute reads `orientation` for the tour block).
_STEP_EXTRA_DECISIONS = {
    "posture": ("operator_name", "launch_handbrake"),
    "claude_md_seed": ("operator_name", "owner_profile"),
    "unimatrix_device": tuple(RUNTIME_HOSTS),
    "engine_setup": tuple(RUNTIME_HOSTS),
}


def consumed_decisions(only: set[str]) -> set[str]:
    """Decision ids the `--only` selection consumes: its steps' decisions and the extras they read."""
    ids = {"orientation"}
    for sid in only:
        if sid in STEP_DECISION:
            ids.add(STEP_DECISION[sid])
        ids.update(_STEP_EXTRA_DECISIONS.get(sid, ()))
    return ids


def resolve_answers(raw: dict, permission_mode: str | None, non_interactive: bool,
                    only: set[str] | None = None) -> tuple[dict, list[str]]:
    """Merge `raw` over declared defaults. Returns (answers, problems). With `only`, a decision no selected
    step consumes is neither required nor validated nor carried into the answers."""
    decisions = {d.id: d for d in build_decisions(permission_mode)}
    consumed = consumed_decisions(only) if only else None
    problems = [f"unknown decision id: {k}" for k in raw
                if k not in decisions and k not in ("consent", "plan_id", "sandbox", *SANDBOX_STR_KEYS)]
    answers: dict = {}
    if "sandbox" in raw:
        if isinstance(raw["sandbox"], bool):
            answers["sandbox"] = raw["sandbox"]
        else:
            problems.append("sandbox must be JSON true or false")
    for key in SANDBOX_STR_KEYS:
        if key in raw:
            if isinstance(raw[key], str) and raw[key]:
                answers[key] = raw[key]
            else:
                problems.append(f"{key} must be a non-empty string")
    risky = {s.id for s in STEPS if s.risky}
    consent = raw.get("consent", {})
    if not isinstance(consent, dict):
        problems.append("consent must be an object of booleans keyed by risky step id")
        consent = {}
    for sid, granted in consent.items():
        if sid not in risky:
            problems.append(f"consent: {sid!r} is not a risky step ({sorted(risky)})")
        elif not isinstance(granted, bool):
            problems.append(f"consent.{sid} must be JSON true or false, not {type(granted).__name__} {granted!r}; string booleans are not coerced")
    answers["consent"] = {k: v for k, v in consent.items() if k in risky and isinstance(v, bool)}
    if "plan_id" in raw:
        if isinstance(raw["plan_id"], str) and PLAN_ID_RE.fullmatch(raw["plan_id"]):
            answers["plan_id"] = raw["plan_id"]
        else:
            problems.append("plan_id must match [A-Za-z0-9_-]{1,64}")
    profile = raw.get("machine_profile") or decisions["machine_profile"].default
    for did, d in decisions.items():
        if consumed is not None and did not in consumed:
            continue
        if did in raw:
            value = raw[did]
        elif did == "launch_handbrake":
            # invariant: only a human's answer is recorded; an unanswered run leaves the setting absent.
            if (recorded_handbrake := _identity_handbrake()) is None:
                continue
            value = recorded_handbrake
        elif did == "guard_level":
            value = default_guard_level(profile)
        else:
            value = d.default
        if value is None and did == "posture" and (recorded_posture := _identity_posture()):
            value = recorded_posture
            answers.setdefault("inherited", {})["posture"] = recorded_posture
        elif did == "orientation" and did not in raw and _orientation_recorded():
            value = "later"
        if value is None:
            if did == "posture":
                problems.append("posture: no answer; the human chooses it and none is recorded by an earlier install; an identity value is never applied silently")
            elif d.level == "required":
                problems.append(f"required decision has no answer and no default: {did}")
            continue
        allowed = [o.split(":")[0] for o in d.options] if did == "posture" else list(d.options)
        if did == "codex_runtime" and value == "configure":
            problems.append("codex_runtime: 'configure' is retired; use 'enrol' (or 'skip')")
        elif allowed != ["<free text>"] and value not in allowed:
            problems.append(f"{did}: {value!r} not one of {allowed}")
        answers[did] = value
    answers["defaulted"] = [k for k in RUNTIME_HOSTS if k not in raw]
    for extra in OPTIONAL_EXTRAS:
        if extra.presumed and extra.step in risky and answers.get(extra.id) == extra.accept:
            answers["consent"].setdefault(extra.step, True)
    return answers, problems


# --------------------------------------------------------------------------- steps


STAGES = ("host", "artifact", "load", "self-test", "inspection")


@dataclass
class StepResult:
    status: str
    detail: str = ""
    follow_up: str = ""
    stage: str = ""  # readiness stage of a FAILED result, one of STAGES
    retryable: bool = False  # True only when a subprocess invocation failed (non-zero exit, timeout, spawn error)


def _fail(stage: str, detail: str, follow_up: str = "", *, retryable: bool = False) -> StepResult:
    return StepResult(FAILED, detail, follow_up, stage, retryable)


def _fail_run(stage: str, rc: int, detail: str, follow_up: str = "") -> StepResult:
    """FAILED from a `run` result (an invocation failure, so retryable); BLOCKED when the OS refused the launch."""
    if isinstance(rc, LaunchBlocked):
        return StepResult(BLOCKED, f"{detail} (launch blocked by Smart App Control)",
                          follow_up or LAUNCH_BLOCKED_REMEDY, stage)
    if not follow_up and isinstance(rc, SpawnFailure):
        follow_up = "the command could not be launched or timed out; check the tool is installed, then retry"
    return _fail(stage, detail, follow_up, retryable=True)


@dataclass
class Ctx:
    answers: dict
    permission_mode: str | None = None
    extras: list = field(default_factory=list)
    restart_needed: bool = False
    next_session: list = field(default_factory=list)
    engine_deps_failed: str = ""  # detail of a failed engine_deps step; engine-backed steps refuse to spawn
    engine_root: str = ""  # set by step_engine_root; the receipt writer imports the setup-state module from it
    substrate_failed: bool = False
    required_engine_failures: list[str] = field(default_factory=list)
    failed_hosts: set[str] | None = None  # hosts the device enrolment reported failed; None when no HOSTS line appeared
    engine_setup_device_only: bool = False  # engine_setup failed only at [unimatrix-device]; each runtime step judges its own host
    sandbox: bool = False  # answers.sandbox: a throwaway headless build; no Unimatrix enrolment, plugin installed from the mirror


SANDBOX_NO_UNIMATRIX = "sandbox: no Unimatrix enrolment"
SANDBOX_ENV_KEYS = ("HOME", "CLAUDE_CONFIG_DIR", "COORDINATOR_SETTINGS_HOME")
SANDBOX_SUBSTRATE_BASE = "substrate-base"  # under the sandbox settings-home: the substrate's CLAUDE_HOME in sandbox mode
SANDBOX_STR_KEYS = ("engine_root", "plugin_market", "plugin_mirror")


def sandbox_refusal(raw: dict, cli_engine_root: str | None) -> str:
    """Why sandbox mode cannot start, naming the missing key; "" when its preconditions hold."""
    for key in SANDBOX_ENV_KEYS:
        if not os.environ.get(key) and not (key == "HOME" and os.environ.get("USERPROFILE")):
            return f"sandbox mode needs {key} set to the sandbox root; it is unset"
    root = cli_engine_root or (raw.get("engine_root") if isinstance(raw.get("engine_root"), str) else "")
    if not root:
        return "sandbox mode needs answers.engine_root (or --engine-root): the engine checkout to register for this sandbox"
    return sandbox_engine_refusal(root)


def sandbox_engine_refusal(root: str) -> str:
    """Why `root` cannot be a sandbox engine_root (DR-331: an engine root is a stamped build); "" when it can."""
    base = Path(root).expanduser()
    if not base.is_dir():
        return f"sandbox engine_root {root} is not a directory"
    if not (base / "coordinator_core" / "_engine_stamp").is_file():
        return (f"sandbox engine_root {root} has no coordinator_core/_engine_stamp: a sandbox registers a published "
                "engine build, not a source checkout")
    return ""


def _sandbox_receipt_stale(state, ctx: "Ctx") -> str:
    """In sandbox mode, why the imported receipt writer would write outside CLAUDE_CONFIG_DIR; "" when it lands inside."""
    if not ctx.sandbox:
        return ""
    target = Path(state._state_file(dict(os.environ))).resolve()
    if claude_dir().resolve() in target.parents:
        return ""
    return (f"the engine's setup-state writer resolves the receipt to {target}, outside {claude_dir()}: "
            f"stale engine ref {_head_sha(Path(ctx.engine_root)) if ctx.engine_root else ''}; republish the engine mirror")


def _agent_klabauter_root_args(ctx: "Ctx", script: Path) -> list[str]:
    """`--agent-klabauter-live-root <engine>` in sandbox mode, which lifts setup.py's durable-root refusal; empty otherwise."""
    return ["--agent-klabauter-live-root", ctx.engine_root or str(script.parents[1])] if ctx.sandbox else []


def _skip_hosts_args(answers: dict) -> list[str]:
    """The `--skip-hosts` argv tail for the hosts the operator skipped; empty keeps the recorded skips."""
    skipped = skipped_runtime_hosts(answers)
    return ["--skip-hosts", ",".join(skipped)] if skipped else []


def _host_cli_present(host: str) -> bool:
    """True when `host`'s CLI is on PATH; True also when the registry cannot be read, so the engine decides."""
    try:
        binaries = _load_host_registry().spec(host).binaries
    except (HostRegistryUnavailable, KeyError):
        return True
    return any(shutil.which(b) for b in binaries)


_HOSTS_LINE_RE = re.compile(r"^HOSTS\s+(\{.*\})\s*$", re.M)


def parse_hosts_line(text: str) -> set[str] | None:
    """The `failed` hosts of unimatrix-install's final `HOSTS {json}` line; None for an older engine without one."""
    found = _HOSTS_LINE_RE.findall(text or "")
    if not found:
        return None
    try:
        failed = json.loads(found[-1]).get("failed")
    except (ValueError, AttributeError):
        return None
    return {str(h) for h in failed} if isinstance(failed, list) else None


def step_codex_runtime(ctx: Ctx) -> StepResult:
    return _step_host_runtime(ctx, "codex_runtime", "Codex")


def _step_host_runtime(ctx: Ctx, key: str, label: str) -> StepResult:
    """Enrol `key`'s host after successful base installation: an answered enrol runs the strict leg for a
    present CLI and stages an absent one; a defaulted answer is the device step's."""
    host = RUNTIME_HOSTS[key]
    if ctx.sandbox:
        return StepResult(SKIPPED, SANDBOX_NO_UNIMATRIX)
    try:
        if not runtime_requested(ctx.answers, key):
            return StepResult(SKIPPED, f"{label} runtime skipped")
    except ValueError as exc:
        return _fail("host", str(exc))
    if key in (ctx.answers.get("defaulted") or ()):
        return StepResult(SKIPPED, f"{label} runtime not answered; the Unimatrix device step enrols it when its CLI is present")
    if not _host_cli_present(host):
        return StepResult(SKIPPED, f"{label} CLI not on PATH; staged by the device step and enrolled when it appears")
    if ctx.required_engine_failures:
        return _fail("load", "required prerequisite failed: " + "; ".join(ctx.required_engine_failures) +
                     f"; {label} runtime not enrolled")
    if ctx.engine_deps_failed or ctx.substrate_failed:
        return _fail("load", f"base/substrate failed; {label} runtime not enrolled")
    if ctx.failed_hosts is not None and host in ctx.failed_hosts:
        return _fail("load", f"{label} device enrolment failed (see the engine_setup/unimatrix_device output); {label} runtime not enrolled")
    script, why = _engine_setup_script()
    if script is None:
        return _fail("artifact", why)
    try:
        proc = subprocess.run(
            [_python(), str(script), "--host", host, "--enroll-runtime"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
            errors="replace", env=_child_env(CLAUDE_PLUGIN_ROOT=str(plugin_root())),
            timeout=60, creationflags=_no_console())
    except (OSError, subprocess.TimeoutExpired) as exc:
        return _fail("load", str(exc), retryable=True)
    detail = _proc_text(proc)
    return StepResult(RAN, detail) if proc.returncode == 0 else _fail("load", f"{label} enrollment exited {proc.returncode}: {detail}")


def step_agy_runtime(ctx: Ctx) -> StepResult:
    return _step_host_runtime(ctx, "agy_runtime", "Agy")


def step_grok_runtime(ctx: Ctx) -> StepResult:
    return _step_host_runtime(ctx, "grok_runtime", "Grok")


def step_muse_runtime(ctx: Ctx) -> StepResult:
    return _step_host_runtime(ctx, "muse_runtime", "Muse")


def step_vibe_runtime(ctx: Ctx) -> StepResult:
    return _step_host_runtime(ctx, "vibe_runtime", "Vibe")


def step_unimatrix_device(ctx: Ctx) -> StepResult:
    """Enrol this device in Unimatrix: relay, router code and login agent, then every detected host not skipped; an absent host is staged."""
    if ctx.sandbox:
        return StepResult(SKIPPED, SANDBOX_NO_UNIMATRIX)
    if ctx.engine_deps_failed or ctx.substrate_failed:
        return _fail("load", "base/substrate failed; Unimatrix device not enrolled")
    ok, root = _engine_root()
    script = Path(root) / "coordinator" / "bin" / "unimatrix-install.py" if ok else None
    if script is None or not script.is_file():
        return _fail("artifact", f"unimatrix-install.py not found under engine root {root or '(unresolved)'}")
    try:
        proc = subprocess.run(
            [_python(), str(script), "--enroll-device", *_skip_hosts_args(ctx.answers)],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
            errors="replace", env=_child_env(CLAUDE_PLUGIN_ROOT=str(plugin_root())),
            timeout=180, creationflags=_no_console())
    except (OSError, subprocess.TimeoutExpired) as exc:
        return _fail("load", str(exc), retryable=True)
    detail = _proc_text(proc)
    ctx.failed_hosts = parse_hosts_line(detail)
    return StepResult(RAN, detail) if proc.returncode == 0 else _fail("load", f"Unimatrix device enrollment exited {proc.returncode}: {detail}")


def _read_json(path: Path) -> dict:
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return obj if isinstance(obj, dict) else {}


def _read_json_strict(path: Path) -> dict | None:
    """Like `_read_json`, but None when the file exists and cannot be read as a JSON object."""
    if not path.exists():
        return {}
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def _write_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def _installer_helper(name: str) -> types.ModuleType:
    """Both published installers use their own tree, independent of the plugin and sys.path."""
    root = Path(__file__).resolve().parents[2]
    relative = Path("bin") / "lib" / f"{name}.py"
    paths = (root / relative, root / "coordinator" / relative)
    for candidate in paths:
        try:
            helper = candidate.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if not helper.is_relative_to(root) or not helper.is_file():
            continue
        spec = importlib.util.spec_from_file_location(f"_installer_{name}", helper)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    raise FileNotFoundError(f"No installer helper in this tree. Checked {paths[0]} and {paths[1]}")


def _ml_helper():
    return _installer_helper("machine_local_impl_resolve")


def _recorded_value(key: str) -> str | None:
    """This box's registry value for `key`, read in process; None when unset, unreadable or the helper cannot load."""
    try:
        rc, current, _error = _ml_helper().read_key(key, home=str(settings_home()))
    except Exception:  # noqa: BLE001 - an unanswered read-back falls through to the write
        return None
    return current if rc == 0 else None


def _machine_local_set(key: str, value: str) -> StepResult:
    """Set `key` in the machine-local registry in process: the installer's interpreter cannot import coordinator_core.

    A registry value already equal to `value` is INHERITED with no write. The substrate step's forwarder must be
    present. A refused or impossible write is a retryable failure carrying the reader's reason.
    """
    if not forwarder("machine-local"):
        return _fail("artifact", "machine-local forwarder absent (run the substrate step first)")
    if _recorded_value(key) == value:
        return StepResult(INHERITED, f"{key} already {value}")
    try:
        rc, error = _ml_helper().write_key(key, value, home=str(settings_home()))
    except Exception as exc:  # noqa: BLE001 - a helper that cannot load is a failed write
        rc, error = 2, f"{type(exc).__name__}: {exc}"
    return StepResult(RAN, f"{key}={value}") if rc == 0 else _fail_run("load", rc, error)


def step_forwarder_route(ctx: Ctx) -> StepResult:
    """Persist the chosen forwarder route in-process (the machine-local forwarder is not deposited yet)."""
    route = ctx.answers.get("forwarder_route")
    if route is None:
        return StepResult(SKIPPED, "no forwarder route choice on this platform")
    root = ctx.engine_root
    inserted = bool(root) and root not in sys.path
    if inserted:
        sys.path.insert(0, root)
    try:
        from coordinator_core.machine_resolver import registry_get, registry_set
        if registry_get(_FORWARDER_ROUTE_KEY) == route:
            return StepResult(INHERITED, f"{_FORWARDER_ROUTE_KEY} already {route}")
        registry_set(_FORWARDER_ROUTE_KEY, route)
    except Exception as exc:
        return _fail("load", f"cannot set {_FORWARDER_ROUTE_KEY}: {type(exc).__name__}: {exc}", retryable=True)
    finally:
        if inserted and root in sys.path:
            sys.path.remove(root)
    return StepResult(RAN, f"{_FORWARDER_ROUTE_KEY}={route}")


_FORWARDER_ROUTE_KEY = "coordinator.forwarder_route"


def step_orientation(ctx: Ctx) -> StepResult:
    fwd = forwarder("coordinator-setup-state")
    if ctx.answers.get("orientation") != "tour-now":
        return StepResult(SKIPPED, "orientation deferred by answer",
                          "say 'walk me through the coordinator' any time")
    if fwd:
        run([fwd, "record", "orientation_started"], timeout=30)
    return StepResult(RAN, "tour Movements 2-4 run inline after this block",
                      "run the `tour` movements in this result, in this session")


_UNREAL_ENV = ("UE_ROOT", "UE_ENGINE_ROOT", "UNREAL_ENGINE_ROOT")


def _unreal_box() -> bool:
    """True when a signal says this box does Unreal work; the editor binary's absence alone is no signal."""
    if any(os.environ.get(v) for v in _UNREAL_ENV):
        return True
    return any(k.startswith(("ue.", "unreal.")) or "unreal" in k for k in _registry_flat())


def step_system_prereqs(ctx: Ctx) -> StepResult:
    manifest = _read_json(manifest_path())
    missing = []
    for item in manifest.get("system_prerequisites", []):
        if item["id"] == "python":
            continue
        cmd = {"claude_code": "claude", "git_lfs": "git-lfs", "1password_cli": "op",
               "ue": "UnrealEditor"}.get(item["id"], item["id"])
        if item["id"] in ("longpaths", "clone_auth", "bash"):
            continue
        if item["id"] == "ue" and not _unreal_box():
            continue
        if not shutil.which(cmd):
            missing.append(f"{item['id']}({item['tier']})")
    hard = [m for m in missing if m.endswith("(hard)")]
    detail = "missing: " + ", ".join(missing) if missing else "all probed prerequisites present"
    follow_up = "install the missing tools; remediation text is in the manifest" if missing else ""
    return _fail("host", detail, follow_up) if hard else StepResult(RAN, detail, follow_up)


def step_engine_root(ctx: Ctx) -> StepResult:
    if ctx.sandbox:
        root = _SANDBOX_ENGINE_ROOT or str(ctx.answers.get("engine_root") or "")
        if not root:
            return _fail("artifact", "sandbox mode has no engine_root", "set answers.engine_root (or --engine-root) to the published engine")
        why = sandbox_engine_refusal(root)
        if why:
            return _fail("artifact", why, "point engine_root at a published, stamped engine mirror")
        ctx.engine_root = root
        return StepResult(INHERITED, f"sandbox engine root {root}")
    ok, root = _engine_root()
    if ok:
        ctx.engine_root = root
        return StepResult(INHERITED, f"engine root {root}")
    return _fail("artifact", "engine root does not resolve",
                 "clone the engine as a sibling of this plugin clone and register it: machine-local set repos.agent_klabauter <path>")


def _deps_blocked(ctx: Ctx) -> StepResult | None:
    if not ctx.engine_deps_failed:
        return None
    return _fail("load", f"engine_deps failed: {ctx.engine_deps_failed}",
                 "fix the engine_deps step, then re-run the install")


def step_engine_deps(ctx: Ctx) -> StepResult:
    script, why = _engine_setup_script()
    if script is None:
        ctx.engine_deps_failed = why
        return _fail("load", why, "clone the engine as a sibling of this plugin clone and register it: machine-local set repos.agent_klabauter <path>")
    rc, out = run(_py(str(script), "--deps-only", "--i-am-agent", *_agent_klabauter_root_args(ctx, script)), timeout=600)
    detail = out.splitlines()[-1] if out else f"exited {rc}"
    if rc == 0:
        return StepResult(RAN, detail)
    ctx.engine_deps_failed = detail
    return _fail_run("load", rc, detail, "provision the engine deps: python <engine>/scripts/setup.py --deps-only")


def step_substrate(ctx: Ctx) -> StepResult:
    blocked = _deps_blocked(ctx)
    if blocked:
        return blocked
    ok, engine = _engine_root()
    if not ok:
        return _fail("artifact", "engine root does not resolve; substrate not deposited")
    env = _child_env(CLAUDE_PLUGIN_ROOT=str(plugin_root()), COORDINATOR_ENGINE_ROOT=engine)
    if ctx.sandbox:
        env["CLAUDE_HOME"] = str(settings_home() / SANDBOX_SUBSTRATE_BASE)  # the substrate appends `.claude` to its base; keep it inside the sandbox
    notes = []
    for name in ("install-substrate.py", "register-coordinator-mirror.py", "check-install-singularity.py"):
        script = Path(engine) / "coordinator" / "lib" / name
        if not script.is_file():
            return _fail("artifact", f"{script} not found")
        try:
            proc = subprocess.run(_py(str(script)), capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=600, env=env,
                                  creationflags=_no_console())
        except (OSError, subprocess.TimeoutExpired) as exc:
            return _fail("artifact", f"{name}: {exc}", retryable=True)
        if proc.returncode != 0:
            return _fail("artifact", f"{name} exited {proc.returncode}: {_proc_text(proc)[-300:]}",
                         retryable=True)
        notes.append(name)
    try:
        with _engine_on_path(engine):
            seed = importlib.import_module("coordinator_core.bash_guards._heavy_admission_seed")
            note = seed.setup_report()
    except Exception as exc:
        note = f"[ADVISORY] heavy_admission seed unavailable ({type(exc).__name__})"
    return StepResult(RAN, "ran " + ", ".join(notes) + (f"\n{note}" if note else ""))


def _claude_home_repo_inherited() -> str:
    """Detail when ~/.claude already sits inside a git repository, else ''."""
    home = claude_dir()
    return f"{home} sits inside a git repository" if any((p / ".git").exists() for p in (home, *home.parents)) else ""


def step_claude_home_repo(ctx: Ctx) -> StepResult:
    home = claude_dir()
    if detail := _claude_home_repo_inherited():
        return StepResult(INHERITED, detail)
    if ctx.answers["track_claude_home"] == "skip":
        return StepResult(SKIPPED, "declined by answer", "the identity file needs a git repository at ~/.claude")
    home.mkdir(parents=True, exist_ok=True)
    rc, out = run(["git", "-C", str(home), "init"], timeout=60)
    if rc != 0:
        return _fail_run("load", rc, out)
    drift = plugin_root() / "bin" / "check-gitignore-template-drift.py"
    if drift.is_file():
        run(_py(str(drift), "--apply"), timeout=60)
    return StepResult(RAN, f"git init {home}; no remote created, nothing pushed")


def _handbrake_follow_up(answers: dict) -> str:
    """The line for a run nobody answered the handbrake question in; '' once it is answered, or on an author box."""
    if "launch_handbrake" in answers or (answers.get("machine_profile") or detect_profile()) == "author":
        return ""
    return ("launch_handbrake has no answer, so the coordinator launchers start agents in auto-approve and you may see "
            "permission prompts again. To stop them (YOLO, recommended), re-run with "
            "--answers '{\"launch_handbrake\": \"yes\"}' --only posture; \"no\" keeps auto-approve and ends this line")


def step_posture(ctx: Ctx) -> StepResult:
    blocked = _deps_blocked(ctx)
    if blocked:
        return blocked
    fwd = forwarder("write-identity-file")
    if not fwd:
        return _fail("artifact", "write-identity-file forwarder absent (run the substrate step first)")
    home = str(claude_dir().parent) if ctx.sandbox else os.environ.get("CLAUDE_HOME") or str(Path.home())
    argv = [fwd, "--claude-home", home, "--operator-name", str(ctx.answers["operator_name"]),
            "--engagement-posture", str(ctx.answers["posture"])]
    detail = f"posture={ctx.answers['posture']}"
    if handbrake := ctx.answers.get("launch_handbrake"):
        argv += ["--launch-handbrake", handbrake]
        detail += f" launch_handbrake={handbrake}"
    rc, out = run(argv, timeout=60)
    return StepResult(RAN, detail, _handbrake_follow_up(ctx.answers)) if rc == 0 else _fail_run("load", rc, out)


_DISPATCH_BY_MODE = {
    "auto": "Dispatch subagents and make routine commits without asking first; ask only before heavyweight or hard-to-reverse actions.",
    "bypass": "Dispatch subagents and make routine commits without asking first; ask only before heavyweight or hard-to-reverse actions.",
    "bypassPermissions": "Dispatch subagents and make routine commits without asking first; ask only before heavyweight or hard-to-reverse actions.",
    "plan": "Present the whole plan once and wait for approval; after approval, dispatch subagents and commit without further prompts.",
    "acceptEdits": "Edits need no confirmation; ask before dispatching subagents, committing, or running other commands.",
    "default": "Ask before each change, including dispatching subagents and committing.",
}
_DISPATCH_BY_POSTURE = {
    "precision": "Show proposed changes before making them and consult often, including on implementation detail.",
    "default": "Act on engineering calls autonomously and surface tradeoffs before forks.",
    "substrate-free": "Report at milestones and surface only ship-level and product-level decisions.",
}


OWNER_PROFILE_PLACEHOLDER = (
    "Role, what this machine is for, and preferred tone: not yet recorded. Tell the EM and it will write them here."
)


def claude_md_values(answers: dict, permission_mode: str | None) -> dict:
    """Placeholder values for CLAUDE.md.tmpl, derived from the answers; no owner-voice prose."""
    mode = permission_mode or "default"
    posture = answers["posture"]
    dispatch = _DISPATCH_BY_MODE.get(mode, _DISPATCH_BY_MODE["default"])
    return {
        "PM_NAME": str(answers["operator_name"]),
        "OWNER_PROFILE": str(answers.get("owner_profile") or OWNER_PROFILE_PLACEHOLDER),
        "PERMISSION_MODE": mode,
        "POSTURE": f"{posture}: {POSTURE_OPTIONS[posture]}",
        "DISPATCH_AND_COMMIT_PREFERENCE": f"{dispatch} {_DISPATCH_BY_POSTURE[posture]}",
    }


def unresolved_placeholders(text: str) -> list[str]:
    import re
    return sorted(set(re.findall(r"\{\{[^}]*\}\}", text)))


#: The one DoE-presence predicate (stdlib only: steps run before any engine is importable).
#: `scripts/setup.py` loads this module by path and calls the same functions.
_DOE_EVIDENCE_REGISTRY_KEYS = (
    "repos.content_root",
    "engine.working_repos.content_root",
    "plugin.mirrors.agent-coordinator.live_path",
)
_CONTENT_ROOT_POINTER_NAMES = (".coordinator-content-root", ".coordinator-content-root")  # private-name-ok: compat-fallback
_DEV_CLONE_DISTINCTIVE_MARKERS = (
    "canonical-structure.yaml",
    "artifact-shape-contract",
    "cockpit-contract",
)


def _registry_dir() -> Path:
    override = os.environ.get("MACHINE_LOCAL_REGISTRY_DIR")
    return Path(override) if override else settings_home() / "machine-local"


def _registry_flat() -> dict:
    """Merged `registry.toml` + `registry.local.toml` (later wins) as dotted keys; {} when unreadable."""
    try:
        import tomllib
    except ImportError:
        return {}
    reg_dir = _registry_dir()

    def flatten(data: dict, prefix: str = "") -> dict:
        out: dict = {}
        for k, v in data.items():
            if isinstance(v, dict):
                out.update(flatten(v, f"{prefix}{k}."))
            else:
                out[f"{prefix}{k}"] = v
        return out

    def read_registry(path: Path) -> str:
        # The installer can run before an engine is importable; only then does the plain read stand.
        try:
            from coordinator_core.shared_read import read_bytes_shared
        except ImportError:
            return path.read_text(encoding="utf-8")
        return read_bytes_shared(path).decode("utf-8")

    merged: dict = {}
    for name in ("registry.toml", "registry.local.toml"):
        try:
            merged.update(flatten(tomllib.loads(read_registry(reg_dir / name))))
        except (OSError, ValueError):
            continue
    return {k: _expand_keyref(v, merged) if isinstance(v, str) else v for k, v in merged.items()}


def _expand_keyref(value: str, flat: dict) -> str:
    """`${repos.x}/tail` with the key's value put in; an unset or circular reference stays as written.
    Own copy of `machine_resolver.expand_keyref`: the installer can run before an engine is importable."""
    raw, tail = value, ""
    for _ in range(8):
        m = re.match(r"^\$\{([\w.\-]+)\}((?:[/\\].*)?)$", value, re.DOTALL)
        if m is None:
            return value.rstrip("/\\") + tail if tail else value
        if m.group(2):
            tail = "/" + m.group(2).lstrip("/\\") + tail
        value = str(flat.get(m.group(1)) or "").strip()
        if not value:
            break
    return raw


def doe_evidence_values() -> list[str]:
    """Raw values that may name the DoE tree: content-root pointer files, then `_DOE_EVIDENCE_REGISTRY_KEYS`."""
    values: list[str] = []
    for name in _CONTENT_ROOT_POINTER_NAMES:
        for base in (settings_home() / "machine-local", claude_dir()):
            try:
                values.append((base / name).read_text(encoding="utf-8").strip())
            except OSError:
                continue
    flat = _registry_flat()
    values.extend(str(flat.get(key) or "") for key in _DOE_EVIDENCE_REGISTRY_KEYS)
    return values


def _is_registered_publish_mirror(path: Path) -> bool:
    flat = _registry_flat()
    target = os.path.normcase(os.path.realpath(path))
    for key, raw in flat.items():
        if key.startswith("publish.mirrors.") and key.endswith(".path") and raw:
            mirror = os.path.normcase(os.path.realpath(str(raw))).rstrip(os.sep)
            if target == mirror or target.startswith(mirror + os.sep):
                return True
    return False


def has_doe_dev_clone_marker(path: Path) -> bool:
    """True iff `path/coordinator/` carries a DoE-only dev-clone marker (the published repo has none)."""
    coordinator_dir = path / "coordinator"
    return coordinator_dir.is_dir() and any(
        (coordinator_dir / marker).exists() for marker in _DEV_CLONE_DISTINCTIVE_MARKERS
    )


def is_doe_tree(path: Path, is_publish_mirror: Callable[[Path], bool] | None = None) -> bool:
    """True iff `path` is a DoE source tree: an existing directory that is not a registered publish
    mirror and carries the `.coordinator-dev-repo` sentinel or the dev-clone markers. Decided from
    contents, never from the directory name."""
    mirror = is_publish_mirror or _is_registered_publish_mirror
    return (
        path.is_dir()
        and not mirror(path)
        and ((path / ".coordinator-dev-repo").is_file() or has_doe_dev_clone_marker(path))
    )


def doe_tree_from_evidence(
    values: list[str] | None = None, is_publish_mirror: Callable[[Path], bool] | None = None
) -> Path | None:
    """The DoE source tree this box's evidence names, else None: first of `values`
    (default `doe_evidence_values()`) that passes `is_doe_tree`."""
    for value in (doe_evidence_values() if values is None else values):
        if value and is_doe_tree(Path(value), is_publish_mirror):
            return Path(value)
    return None


def _registry_path_keys(flat: dict) -> list[str]:
    """Registry keys whose value is a filesystem path this box is expected to hold."""
    return sorted(
        k for k, v in flat.items()
        if isinstance(v, str) and v and (
            k.startswith(("repos.", "engine.working_repos."))
            or (k.startswith("publish.mirrors.") and k.endswith(".path"))
            or (k.startswith("plugin.mirrors.") and k.endswith(".live_path"))
        )
    )


def registry_absent_paths() -> dict[str, str]:
    """`{key: path}` for each path-valued registry key absent on this box (publish mirrors: authoring boxes only)."""
    flat = _registry_flat()
    authoring = _authoring_tree_exists()
    return {k: flat[k] for k in _registry_path_keys(flat)
            if not Path(flat[k]).exists() and (authoring or not k.startswith("publish.mirrors."))}


_RENAMED_REPO_SIBLINGS = {"repos.claude_klabauter": "agent-klabauter"}


def _git_remote_urls(repo: Path) -> list[str]:
    """`url =` values of `repo/.git/config`; read as text, no git spawn. Empty for a gitfile or unreadable config."""
    try:
        text = (repo / ".git" / "config").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return re.findall(r"^\s*url\s*=\s*(\S+)", text, re.MULTILINE)


def _verified_sibling(dead: str, name: str) -> Path | None:
    """`<parent of dead>/<name>` when it is an engine checkout whose remote names `name`."""
    sib = Path(dead).parent / name
    if not (sib / "coordinator_core").is_dir():
        return None
    leaf = re.compile(rf"(^|[/:]){re.escape(name)}(\.git)?/?$", re.IGNORECASE)
    return sib if any(leaf.search(u) for u in _git_remote_urls(sib)) else None


_REPLACE_STALE_RC = 5
_REPLACE_ATTEMPTS = 5


def _ml_replace(text: str, expect_sha: str, removes: tuple[str, ...]) -> tuple[int, str]:
    """`machine-local replace` of `registry.local.toml` with `text` through the forwarder: (rc, text).

    The verb compare-and-swaps on `expect_sha` ("absent" or a sha256) under the registry write lock and
    refuses a result dropping a key not in `removes`. rc 5 means the file changed since it was read."""
    fwd = forwarder("machine-local")
    if not fwd:
        return SpawnFailure(127), "machine-local forwarder absent (run the substrate step first)"
    reg = _registry_dir()
    try:
        reg.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".replace-payload-", suffix=".tmp", dir=str(reg))
    except OSError as exc:
        return SpawnFailure(127), f"{type(exc).__name__}: {exc}"
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(text.encode("utf-8"))
        argv = [fwd, "replace", "--from", tmp, "--expect-sha256", expect_sha]
        for key in removes:
            argv += ["--remove", key]
        return run(argv, timeout=60)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _rewrite_registry(target: Path, transform) -> bool:
    """Rewrite `target` through `_ml_replace`; True when the new text landed.

    `transform(old_text)` returns `(new_text, removes)` or None for nothing to do. A stale hash (rc 5)
    re-reads and re-derives, up to `_REPLACE_ATTEMPTS` times; any other failure, or an unreadable target, leaves the file unchanged."""
    for _ in range(_REPLACE_ATTEMPTS):
        try:
            raw = target.read_bytes()
            planned = transform(raw.decode("utf-8"))
        except (OSError, UnicodeDecodeError):
            return False
        if planned is None:
            return False
        rc, _out = _ml_replace(planned[0], hashlib.sha256(raw).hexdigest(), tuple(planned[1]))
        if rc == 0:
            return True
        if rc != _REPLACE_STALE_RC or isinstance(rc, SpawnFailure):
            return False
    return False


def repoint_absent_repos() -> dict[str, str]:
    """Repoint an absent renamed-engine key (`_RENAMED_REPO_SIBLINGS`) at its verified sibling clone,
    and register `repos.agent_klabauter` there when that key is unset or dead; returns `{key: new path}`.
    Only the root section of `registry.local.toml` is edited."""
    target = _registry_dir() / "registry.local.toml"
    flat = _registry_flat()
    fixes = {}
    for key, name in _RENAMED_REPO_SIBLINGS.items():
        dead = flat.get(key)
        if isinstance(dead, str) and dead and not Path(dead).exists():
            sib = _verified_sibling(dead, name)
            if sib is not None:
                fixes[key] = str(sib)
    if not fixes:
        return {}
    engine = str(flat.get("repos.agent_klabauter") or "")
    if not (engine and Path(engine).exists()):
        fixes["repos.agent_klabauter"] = next(iter(fixes.values()))

    def transform(text: str) -> tuple[str, tuple[str, ...]]:
        table = re.search(r"^\s*\[", text, re.MULTILINE)
        root, tables = (text[:table.start()], text[table.start():]) if table else (text, "")
        for key, value in fixes.items():
            line = f'"{key}" = {json.dumps(value)}\n'
            root, n = re.subn(r'^"' + re.escape(key) + r'"[ \t]*=.*\n?', lambda _m, line=line: line, root, flags=re.MULTILINE)
            if not n:
                root = root + ("" if root.endswith("\n") or not root else "\n") + line
        return root + tables, ()

    if not _rewrite_registry(target, transform):
        return {}
    return fixes


def prune_absent_repos() -> list[str]:
    """Drop absent `repos.*` lines from `registry.local.toml` (flat quoted-key shape only, root
    section only); returns the keys removed. A repo whose path exists is never touched."""
    target = _registry_dir() / "registry.local.toml"
    absent = [k for k in registry_absent_paths() if k.startswith("repos.")]
    removed: list[str] = []

    def transform(text: str) -> tuple[str, tuple[str, ...]] | None:
        removed.clear()
        table = re.search(r"^\s*\[", text, re.MULTILINE)
        root, tables = (text[:table.start()], text[table.start():]) if table else (text, "")
        for key in absent:
            root, n = re.subn(r'^"' + re.escape(key) + r'"[ \t]*=.*\n?', "", root, flags=re.MULTILINE)
            if n:
                removed.append(key)
        return (root + tables, tuple(removed)) if removed else None

    return list(removed) if _rewrite_registry(target, transform) else []


def rewrite_content_root_pointers() -> list[str]:
    """Point every existing `_CONTENT_ROOT_POINTER_NAMES` file at `repos.content_root` when it
    names another path; returns the files rewritten. Nothing is created and an absent root is no target."""
    root = str(_registry_flat().get("repos.content_root") or "").strip()
    if not root or not Path(root).exists():
        return []

    def norm(p: str) -> str:
        return os.path.normcase(os.path.normpath(p))

    rewritten = []
    for name in _CONTENT_ROOT_POINTER_NAMES:
        for base in (_registry_dir(), claude_dir()):
            ptr = base / name
            try:
                current = ptr.read_text(encoding="utf-8").strip()
            except OSError:
                continue
            if norm(current) != norm(root):
                ptr.write_text(root + "\n", encoding="utf-8", newline="\n")
                rewritten.append(str(ptr))
    return rewritten


def _is_absolute_anywhere(s: str) -> bool:
    return Path(s).is_absolute() or PureWindowsPath(s).is_absolute()


def _missing_mcp_paths(spec: dict) -> list[str]:
    """The command (resolved on PATH when bare) and absolute argument paths of an MCP spec that are absent."""
    cmd = spec.get("command")
    args = spec.get("args")
    missing = []
    if isinstance(cmd, str) and cmd:
        if not (shutil.which(cmd) or (_is_absolute_anywhere(cmd) and Path(cmd).exists())):
            missing.append(cmd)
    missing += [a for a in (args if isinstance(args, list) else []) if isinstance(a, str)
                and _is_absolute_anywhere(a) and not Path(a).exists()]
    return missing


def _is_rag_server(name: str) -> bool:
    """True for a example-retrieval-repo registration or one of the servers it is split into."""
    return "project-rag" in name or "project_rag" in name or name in ("this-repo", "reference-library", "index-builder")


def dangling_rag_mcp() -> list[str]:
    """One line per example-retrieval-repo MCP registration whose command or absolute argument path is absent
    on this box (a bare command is resolved on PATH). Covers Claude's JSON configs and Grok's
    `config.toml` (user and cwd). Reads config files only: no spawn, no network."""
    home = Path(os.environ.get("CLAUDE_HOME") or Path.home())
    found = []
    for path in (claude_dir() / "settings.json", home / ".claude.json", Path.cwd() / ".mcp.json"):
        cfg = _read_json(path)
        projects = cfg.get("projects")
        scopes = [cfg] + [p for p in (projects.values() if isinstance(projects, dict) else []) if isinstance(p, dict)]
        for scope in scopes:
            servers = scope.get("mcpServers")
            for name, spec in (servers.items() if isinstance(servers, dict) else []):
                if not _is_rag_server(name) or not isinstance(spec, dict):
                    continue
                missing = _missing_mcp_paths(spec)
                if missing:
                    found.append(f"{path}: {name} -> {', '.join(missing)}")
    for path in (Path.home() / ".grok" / "config.toml", Path.cwd() / ".grok" / "config.toml"):
        for name, spec in _toml_mcp_servers(path):
            if not _is_rag_server(name):
                continue
            missing = _missing_mcp_paths(spec)
            if missing:
                found.append(f"{path}: {name} -> {', '.join(missing)}")
    return sorted(set(found))


def _toml_mcp_servers(path: Path) -> list[tuple[str, dict]]:
    """(name, spec) per MCP server in a host TOML config: any top-level `*mcp*` table of named
    tables, or array of tables carrying a `name`. Unreadable or malformed TOML yields nothing."""
    import tomllib
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out: list[tuple[str, dict]] = []
    for key, val in data.items():
        if "mcp" not in key.lower():
            continue
        if isinstance(val, dict):
            out += [(n, s) for n, s in val.items() if isinstance(s, dict)]
        elif isinstance(val, list):
            out += [(str(s.get("name") or ""), s) for s in val if isinstance(s, dict)]
    return out


def _author_plugin_dir_box() -> bool:
    """True when this box delivers coordinator from a DoE/content_root checkout rather than a marketplace plugin."""
    return (
        doctrine_root() is not None
        or doe_tree_from_evidence() is not None
        or _manifest_bearing_content_root() is not None
    )


def _legacy_coordinator_claude_registrations() -> list[str]:
    """Legacy `coordinator@coordinator-claude` registrations present on a `--plugin-dir` author box."""
    return _registered_legacy_plugin() if _author_plugin_dir_box() else []


def _registered_legacy_plugin() -> list[str]:
    """Every place Claude Code still lists the retired plugin."""
    found: list[str] = []
    settings_path = claude_dir() / "settings.json"
    settings = _read_json(settings_path)
    enabled = settings.get("enabledPlugins")
    if isinstance(enabled, dict) and _LEGACY_PLUGIN_KEY in enabled:
        found.append(f"{settings_path}: enabledPlugins.{_LEGACY_PLUGIN_KEY}")
    installed_path = claude_dir() / "plugins" / "installed_plugins.json"
    installed = _read_json(installed_path)
    plugins = installed.get("plugins") if isinstance(installed.get("plugins"), dict) else installed
    if isinstance(plugins, dict) and _LEGACY_PLUGIN_KEY in plugins:
        found.append(f"{installed_path}: {_LEGACY_PLUGIN_KEY}")
    return found


def retire_legacy_coordinator_claude() -> list[str]:
    """Remove legacy `coordinator@coordinator-claude` registrations on a `--plugin-dir` author box."""
    if not _author_plugin_dir_box():
        return []
    retired: list[str] = []
    settings_path = claude_dir() / "settings.json"
    settings = _read_json_strict(settings_path)
    if isinstance(settings, dict):
        enabled = settings.get("enabledPlugins")
        if isinstance(enabled, dict) and _LEGACY_PLUGIN_KEY in enabled:
            del enabled[_LEGACY_PLUGIN_KEY]
            _write_json(settings_path, settings)
            retired.append(f"{settings_path}: retired {_LEGACY_PLUGIN_KEY}")
    installed_path = claude_dir() / "plugins" / "installed_plugins.json"
    installed = _read_json_strict(installed_path)
    if isinstance(installed, dict):
        container = installed.get("plugins") if isinstance(installed.get("plugins"), dict) else installed
        if _LEGACY_PLUGIN_KEY in container:
            del container[_LEGACY_PLUGIN_KEY]
            _write_json(installed_path, installed)
            retired.append(f"{installed_path}: retired {_LEGACY_PLUGIN_KEY}")
    return retired


def registry_hygiene_report() -> dict:
    """Read-only view of what `step_registry_hygiene` acts on."""
    return {"absent_paths": registry_absent_paths(), "dangling_rag_mcp": dangling_rag_mcp(),
            "authoring_tree": _authoring_tree_exists(),
            "legacy_coordinator_claude": _legacy_coordinator_claude_registrations()}


def step_registry_hygiene(ctx: Ctx) -> StepResult:
    repointed = repoint_absent_repos()
    absent = registry_absent_paths()
    pruned = prune_absent_repos()
    pointers = rewrite_content_root_pointers()
    retired = retire_legacy_coordinator_claude()
    rag = dangling_rag_mcp()
    notes = []
    if absent:
        notes.append("absent registry paths: " + ", ".join(f"{k}={v}" for k, v in absent.items()))
    if repointed:
        notes.append("repointed repos: " + ", ".join(f"{k}={v}" for k, v in repointed.items()))
    if pruned:
        notes.append("pruned repos: " + ", ".join(pruned))
    if pointers:
        notes.append("rewrote content-root pointers: " + ", ".join(pointers))
    if retired:
        notes.append("retired legacy plugin registrations: " + "; ".join(retired))
    if rag:
        notes.append("dangling example-retrieval-repo MCP: " + "; ".join(rag))
    if absent and not _authoring_tree_exists():
        notes.append("no authoring tree on this box")
    follow_up = "remove or repair the dangling example-retrieval-repo MCP registration" if rag else ""
    if not notes:
        return StepResult(INHERITED, "registry paths and example-retrieval-repo MCP registration resolve")
    return StepResult(RAN if repointed or pruned or pointers or retired else INHERITED, "; ".join(notes), follow_up)


def step_claude_md_seed(ctx: Ctx) -> StepResult:
    if doe_tree_from_evidence():
        return StepResult(INHERITED, "derived from global doctrine")
    fwd = forwarder("render-template")
    if not fwd:
        return _fail("artifact", "render-template forwarder absent (run the substrate step first)")
    tmpl = plugin_root() / "templates" / "CLAUDE.md.tmpl"
    values = claude_md_values(ctx.answers, ctx.permission_mode)
    missing = [p for p in unresolved_placeholders(tmpl.read_text(encoding="utf-8"))
               if p.strip("{}") not in values]
    if missing:
        return _fail("inspection", f"template placeholders with no value: {missing}")
    out = claude_dir() / "CLAUDE.md"
    argv = [fwd, str(tmpl), "-o", str(out), "--guard-sentinel", "coordinator:claude-md-seed:v1"]
    argv += [f"{k}={v}" for k, v in values.items()]
    rc, msg = run(argv, timeout=60)
    if rc == 3:
        return StepResult(INHERITED, "hand-authored CLAUDE.md preserved")
    if rc != 0:
        return _fail_run("load", rc, msg)
    left = unresolved_placeholders(out.read_text(encoding="utf-8"))
    return _fail("inspection", f"unresolved placeholders survive: {left}") if left else \
        StepResult(RAN, "seeded CLAUDE.md from your answers")


def step_machine_profile(ctx: Ctx) -> StepResult:
    return _machine_local_set("coordinator.machine_profile", ctx.answers["machine_profile"])


def step_guard_level(ctx: Ctx) -> StepResult:
    return _machine_local_set("coordinator.guard_level", ctx.answers["guard_level"])


def _plugin_enabled(name: str) -> bool:
    return bool(_read_json(claude_dir() / "settings.json").get("enabledPlugins", {}).get(name))


def _context7_needs_auth() -> bool:
    """True when the harness's `mcp-needs-auth-cache.json` holds an entry for a context7 server."""
    try:
        cache = json.loads((claude_dir() / "mcp-needs-auth-cache.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    keys = cache if isinstance(cache, dict) else {}
    return any("context7" in str(k).lower() for k in keys)


def _context7_inherited() -> str:
    """Detail when context7 is enabled and not awaiting authentication, else ''."""
    return "context7 already enabled" if _plugin_enabled(CONTEXT7_PLUGIN) and not _context7_needs_auth() else ""


#: Risky step id -> probe returning the INHERITED detail ('' when the step still has work to do).
_INHERITED_PROBES: dict[str, Callable[[], str]] = {
    "claude_home_repo": _claude_home_repo_inherited,
    "context7": _context7_inherited,
}


def step_context7(ctx: Ctx) -> StepResult:
    if ctx.answers["context7"] == "skip":
        return StepResult(SKIPPED, "declined by answer")
    if detail := _context7_inherited():
        return StepResult(INHERITED, detail)
    if _plugin_enabled(CONTEXT7_PLUGIN):
        return StepResult(SKIPPED, "context7 enabled but needs authentication",
                          "authenticate context7: run /mcp in a Claude Code session and pick context7")
    claude = shutil.which("claude")
    if not claude:
        return _fail("load", "claude CLI not on PATH")
    rc, out = run([claude, "plugin", "marketplace", "add", CONTEXT7_MARKETPLACE], timeout=180)
    if rc != 0 and "already" not in out.lower():
        return _fail_run("load", rc, f"marketplace add failed: {out}")
    rc, out = run([claude, "plugin", "install", CONTEXT7_PLUGIN], timeout=180)
    if rc != 0:
        return _fail_run("load", rc, out)
    ctx.extras.append("context7")
    ctx.next_session.append("context7 loads next session")
    return StepResult(RAN, "marketplace registered, plugin installed")


def notebooklm_registered() -> bool:
    home = Path(os.environ.get("CLAUDE_HOME") or Path.home())
    for path in (claude_dir() / "settings.json", home / ".claude.json", Path.cwd() / ".mcp.json"):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if any(name in text for name in NOTEBOOKLM_NAMES):
            return True
    return False


def step_notebooklm(ctx: Ctx) -> StepResult:
    if ctx.answers["notebooklm"] == "skip":
        return StepResult(SKIPPED, "declined by answer")
    if notebooklm_registered():
        return StepResult(INHERITED, "NotebookLM MCP server already registered")
    detail = ("not registered; install it per its README (github.com/jacob-bd/gemini-notebook-mcp-cli); "
              "MCP key is `gemini-notebook-mcp` (older: `notebooklm-mcp`)")
    for key in ("notebooklm-mcp", "gemini-notebook-mcp"):
        cmd = shutil.which(key)
        if cmd:
            return StepResult(SKIPPED, detail, f"register with `claude mcp add -s user {key} -- {cmd}`")
    return StepResult(SKIPPED, detail)


def _status_line_launcher_note(command: str) -> str:
    """Suffix naming an unresolved launcher, judged by the checker's resolver; empty when it resolves or the engine is not importable."""
    try:
        from coordinator_core.install.setup_check import resolves_command_head
    except ImportError:
        return ""
    return "" if resolves_command_head(command) else f" (launcher {command} does not resolve)"


def _status_line_resolves(command: str) -> bool:
    """invariant: False when the engine is not importable, so the retired launcher is never removed unverified."""
    try:
        from coordinator_core.install.setup_check import resolves_command_head
    except ImportError:
        return False
    return resolves_command_head(command)


def step_status_lines(ctx: Ctx) -> StepResult:
    if ctx.answers["status_lines"] == "skip":
        return StepResult(SKIPPED, "declined by answer")
    path = claude_dir() / "settings.json"
    doc = _read_json_strict(path)
    if doc is None:
        return _fail("inspection", f"{path} exists but is not a readable JSON object; left untouched",
                     "fix or remove the file, then re-run")
    value = {"type": "command", "command": status_line_cmd(path.parent)}
    current = doc.get("statusLine")
    changed = []
    retired = path.parent / _RETIRED_STATUS_LINE_LAUNCHER
    if current != value:
        if isinstance(current, dict) and current.get("command") \
                and not _is_coordinator_status_line(str(current["command"])):
            inner = settings_home() / "statusline-inner.json"
            if not inner.exists():
                _write_json(inner, current)
        doc["statusLine"] = value
        changed.append("statusLine")
    # subagentStatusLine is deprecated; DoE's AgentRow mod (coordinator/hooks/modules/agent-row.js) renders the row.
    if doc.pop("subagentStatusLine", None) is not None:
        changed.append("removed subagentStatusLine")
    if changed:
        _write_json(path, doc)
    if retired.is_file():
        if _status_line_resolves(value["command"]):
            retired.unlink()
            changed.append(f"removed {_RETIRED_STATUS_LINE_LAUNCHER}")
        else:
            return StepResult(RAN if changed else INHERITED,
                              f"{', '.join(changed) or 'statusLine already wired'}; kept {_RETIRED_STATUS_LINE_LAUNCHER}"
                              f" (launcher {value['command']} does not resolve)")
    if not changed:
        return StepResult(INHERITED, "statusLine already wired" + _status_line_launcher_note(value["command"]))
    ctx.next_session.append("status lines render next session")
    return StepResult(RAN, "wired " + ", ".join(changed))


def step_settings_env(ctx: Ctx) -> StepResult:
    if ctx.answers["settings_env"] == "skip":
        return StepResult(SKIPPED, "declined by answer")
    script = plugin_root() / "bin" / "check-settings-env.py"
    settings = claude_dir() / "settings.json"
    if not settings.exists():
        _write_json(settings, {})
    elif _read_json_strict(settings) is None:
        return _fail("inspection", f"{settings} is not a readable JSON object; left untouched",
                     "fix or remove the file, then re-run")
    rc_c, out_c = run(_py(str(plugin_root() / "lib" / "compaction_defaults.py"),
                       "--apply", str(settings)), timeout=60)
    if rc_c != 0:
        return _fail_run("load", rc_c, out_c.strip() or "compaction_defaults --apply failed")
    if out_c.strip() == "applied":
        ctx.restart_needed = True
        ctx.next_session.append("auto-compact and question-timeout defaults apply next session")
    rc0, _ = run(_py(str(script), "--settings", str(settings)), timeout=60)
    if rc0 == 0:
        return StepResult(INHERITED, "env values already correct")
    rc, out = run(_py(str(script), "--settings", str(settings), "--apply"), timeout=60)
    if rc == 0:
        ctx.restart_needed = True
        ctx.next_session.append("settings env values apply next session")
    detail = out.splitlines()[-1] if out else ""
    return StepResult(RAN, detail) if rc == 0 else _fail_run("load", rc, detail)


def step_hooks_marker(ctx: Ctx) -> StepResult:
    choice = ctx.answers["hooks_marker"]
    if choice == "skip":
        return StepResult(SKIPPED, "declined by answer")
    fwd = forwarder("gen-settings-hooks")
    if not fwd:
        return _fail("artifact", "gen-settings-hooks forwarder absent (run the substrate step first)")
    marker = claude_dir() / ".coordinator-hooks-enabled"
    created = False
    if choice == "create":
        created = not marker.exists()
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
    rc, out = run([fwd], timeout=120)
    if "plugin delivery" in out.lower() or "plugin-side hook delivery" in out.lower():
        if created:
            marker.unlink(missing_ok=True)  # plugin delivers: a marker beside it fires every hook twice
        return StepResult(INHERITED, "plugin delivers the hooks; nothing generated")
    if "no positive marker" in out.lower():
        return StepResult(SKIPPED, "hook generation off and plugin delivery not detected",
                          "answer hooks_marker=create if hooks are not delivered by the plugin")
    detail = out.splitlines()[-1] if out else ""
    return StepResult(RAN, detail) if rc == 0 else _fail_run("load", rc, detail)


def step_currency(ctx: Ctx) -> StepResult:
    if ctx.answers["coordinator_currency"] == "skip":
        return StepResult(SKIPPED, "declined by answer")
    ok, engine = _engine_root()
    script = Path(engine) / "coordinator" / "lib" / "coordinator_currency.py" if ok else None
    if not script or not script.is_file():
        return _fail("artifact", "coordinator_currency.py not found under the engine root")
    rc, out = run(_py(str(script), "write", str(Path.cwd()), str(plugin_root())))
    return StepResult(RAN, "wrote docs/coordinator-currency.yaml") if rc == 0 else _fail_run("load", rc, out)


def _bundled_engine_root() -> Path | None:
    return next(
        (parent for parent in Path(__file__).resolve().parents
         if (parent / "coordinator_core" / "__init__.py").is_file()
         and (parent / "scripts" / "setup.py").is_file()),
        None,
    )


_SANDBOX_ENGINE_ROOT = ""  # the engine checkout a sandbox build was started against; empty outside sandbox mode


def _engine_root() -> tuple[bool, str]:
    """(resolved, root): the sandbox engine when one was pinned, else the bundled, registered or resolver-found engine."""
    if _SANDBOX_ENGINE_ROOT:
        return Path(_SANDBOX_ENGINE_ROOT).is_dir(), _SANDBOX_ENGINE_ROOT
    own_root = _bundled_engine_root()
    if own_root is not None:
        return True, str(own_root)
    registered = str(_registry_flat().get("repos.agent_klabauter") or "").strip()
    if registered and (Path(registered) / "coordinator_core").is_dir():
        return True, registered
    resolver = plugin_root() / "hooks" / "scripts" / "_engine_root.py"
    if not resolver.is_file():
        return False, registered
    rc, out = run(_py(str(resolver)), timeout=60, stdout_only=True)
    root = out.splitlines()[-1].strip() if out.strip() else ""
    return (rc == 0 and bool(root) and Path(root).is_dir()), root


_INTERACTIVE_WALK = False  # True only while main() runs the --express/--custom prompt walk on a terminal


def _file_manager_refusal(ctx: Ctx) -> str:
    """Why this run must not launch a file manager; "" only for an interactive terminal walk outside sandbox and test homes."""
    if ctx.sandbox or _SANDBOX_ENGINE_ROOT:
        return "sandbox run: no file manager"
    if os.environ.get("UNIMATRIX_TEST_HOME"):
        return "test home: no file manager"
    if not _INTERACTIVE_WALK or not _stdin_can_answer():
        return "not an interactive terminal run: no file manager"
    return ""


def step_open_claude_home(ctx: Ctx) -> StepResult:
    if ctx.answers["open_claude_home"] != "open":
        return StepResult(SKIPPED, "declined by answer")
    refusal = _file_manager_refusal(ctx)
    if refusal:
        return StepResult(SKIPPED, refusal, f"browse to {claude_dir()}")
    target = str(claude_dir())
    system = platform.system()
    if system == "Windows":
        argv = ["explorer", target]
    elif system == "Darwin":
        argv = ["open", target]
    else:
        opener = shutil.which("xdg-open")
        if not opener or not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            return StepResult(SKIPPED, "no file manager available", f"browse to {target}")
        argv = [opener, target]
    try:
        subprocess.Popen(argv, creationflags=_no_console(), stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    except OSError as exc:
        return _fail("load", str(exc), f"browse to {target}", retryable=True)
    return StepResult(RAN, f"opened {target}")


def _retarget_legacy_settings_link(link: Path, target: Path) -> bool:
    """Remove a symlink at `link` that points into the legacy settings home so the shortcut is recreated at `target`."""
    if not link.is_symlink() or not target.exists():
        return False
    legacy = Path(os.environ.get("CLAUDE_HOME") or Path.home()) / LEGACY_SETTINGS_DIR_NAME
    current = os.path.normcase(os.path.normpath(os.path.join(os.path.dirname(link), os.readlink(link))))
    base = os.path.normcase(os.path.normpath(str(legacy)))
    if current != base and not current.startswith(base + os.sep):
        return False
    if os.path.normcase(os.path.realpath(link)) == os.path.normcase(os.path.realpath(target)):
        return False
    link.unlink()
    return True


def step_repo_home(ctx: Ctx) -> StepResult:
    """Advisory: link ~/.claude into repo_home and note a non-Dev-Drive repo_home; never FAILED."""
    root = ctx.engine_root
    if not root:
        ok, found = _engine_root()
        root = found if ok else ""
    if not root:
        return StepResult(SKIPPED, "engine root does not resolve; repo_home affordances not applied")
    inserted = root not in sys.path
    if inserted:
        sys.path.insert(0, root)
    try:
        import importlib
        aff = importlib.import_module("coordinator_core.install.repo_home_affordances")
        try:
            home = aff.resolve_repo_home()
        except Exception as exc:  # a typed refusal naming the key: advisory here
            key = getattr(exc, "key", aff.REPO_HOME_KEY)
            return StepResult(SKIPPED, f"repo_home not set ({key})", f"set {key} to enable repo_home shortcuts")
        targets = {"claude-home": claude_dir()}
        try:
            gem = importlib.import_module("coordinator_core.group_em.gem_home")
            targets[gem.DEFAULT_DIRNAME] = gem.resolve_home()
        except Exception:  # unresolvable or checkout-inside home: no group-em shortcut
            pass
        for name, target in targets.items():
            _retarget_legacy_settings_link(home / name, Path(target))
        results = aff.ensure_repo_home_shortcuts(home, targets)
        advisory = aff.dev_drive_advisory(home)
    except Exception as exc:  # advisory: never aborts the block
        return StepResult(SKIPPED, f"repo_home affordances unavailable: {type(exc).__name__}: {exc}")
    finally:
        if inserted and root in sys.path:
            sys.path.remove(root)
    detail = "; ".join(f"{r.name}: {r.status}" + (f" ({r.detail})" if r.detail else "") for r in results)
    status = RAN if any(r.status == aff.CREATED for r in results) else INHERITED
    return StepResult(status, detail or "no shortcuts requested", advisory or "")


@dataclass(frozen=True)
class Step:
    id: str
    fn: Callable[[Ctx], StepResult]
    implements: tuple = ()
    exempt: str = ""  # reason this step implements no manifest entry
    risky: bool = False  # mutates beyond the settings home; needs its own consent
    optional: bool = False  # advisory or presentation-only: its FAILED never withholds the concluded receipt


STEPS: tuple[Step, ...] = (
    Step("orientation", step_orientation, exempt="operator choice: the tour is not an install surface", optional=True),
    Step("system_prereqs", step_system_prereqs, ("system_prerequisites:*",)),
    Step("engine_root", step_engine_root, ("direct_deps:agent-klabauter",)),
    Step("forwarder_route", step_forwarder_route, exempt="operator choice: machine-local setting the substrate step reads"),
    Step("engine_deps", step_engine_deps, exempt="provisions engine deps the substrate scripts import"),
    Step("substrate", step_substrate, exempt="deposits the settings-home forwarders every later step calls"),
    Step("registry_hygiene", step_registry_hygiene, exempt="repairs the machine-local registry the later steps read", optional=True),
    Step("settings_env", step_settings_env, ("required_local_surfaces:settings-env", "required_env_vars:*")),
    Step("claude_home_repo", step_claude_home_repo, exempt="prerequisite of the identity file"),
    Step("posture", step_posture, exempt="operator choice: recorded in the identity file"),
    Step("claude_md_seed", step_claude_md_seed, exempt="operator file seeded from answers"),
    Step("machine_profile", step_machine_profile, exempt="operator choice: machine-local setting"),
    Step("guard_level", step_guard_level, exempt="operator choice: machine-local setting"),
    Step("context7", step_context7, ("required_mcp_surfaces:context7",), optional=True),
    Step("notebooklm", step_notebooklm,
         ("required_mcp_surfaces:gemini-notebook-mcp|required_mcp_surfaces:notebooklm-mcp",), optional=True),
    Step("status_lines", step_status_lines, ("required_local_surfaces:statusline-registration",)),
    Step("hooks_marker", step_hooks_marker, ("required_local_surfaces:hook-delivery",)),
    Step("coordinator_currency", step_currency, exempt="per-repo record, not a machine install surface"),
    Step("repo_home", step_repo_home, exempt="advisory: shortcuts and Dev Drive note for repo_home", optional=True),
    Step("codex_runtime", step_codex_runtime, exempt="operator choice: Codex runtime enrolment through the strict setup path",
         risky=True, optional=True),
    Step("agy_runtime", step_agy_runtime, exempt="operator choice: Agy runtime enrolment through the strict setup path",
         risky=True, optional=True),
    Step("grok_runtime", step_grok_runtime, exempt="operator choice: Grok runtime enrolment through the strict setup path",
         risky=True, optional=True),
    Step("muse_runtime", step_muse_runtime, exempt="operator choice: Muse runtime enrolment through the strict setup path",
         risky=True, optional=True),
    Step("vibe_runtime", step_vibe_runtime, exempt="operator choice: Vibe runtime enrolment through the strict setup path",
         risky=True, optional=True),
    Step("unimatrix_device", step_unimatrix_device, exempt="device enrolment: relay, router code, login agent and every detected host"),
    Step("open_claude_home", step_open_claude_home, exempt="presentation only", optional=True),
)

STEP_DECISION = {"orientation": "orientation", "claude_md_seed": "posture", "claude_home_repo": "track_claude_home", "settings_env": "settings_env", "posture": "posture",
                 "codex_runtime": "codex_runtime", "agy_runtime": "agy_runtime",
                 "grok_runtime": "grok_runtime", "muse_runtime": "muse_runtime", "vibe_runtime": "vibe_runtime",
                 "machine_profile": "machine_profile", "guard_level": "guard_level",
                 "forwarder_route": "forwarder_route",
                 "context7": "context7", "notebooklm": "notebooklm", "status_lines": "status_lines",
                 "hooks_marker": "hooks_marker", "coordinator_currency": "coordinator_currency",
                 "open_claude_home": "open_claude_home"}


# --------------------------------------------------------------------------- drift check


def manifest_entry_ids(manifest: dict) -> set[str]:
    ids: set[str] = set()
    for section in ("direct_deps", "required_mcp_surfaces", "required_local_surfaces",
                    "system_prerequisites"):
        for entry in manifest.get(section, []):
            ids.add(f"{section}:{entry['id']}")
    for name in manifest.get("required_env_vars", []):
        ids.add(f"required_env_vars:{name}")
    return ids


# A step ref whose manifest entry was renamed upstream: the renamed entry satisfies the old ref.
_MANIFEST_RENAMES = {"required_mcp_surfaces:notebooklm-mcp": "required_mcp_surfaces:gemini-notebook-mcp"}


# Manifest entries the installer deliberately no longer implements; the DoE manifest drops them later.
_DEPRECATED_MANIFEST_ENTRIES = frozenset({"required_local_surfaces:subagent-statusline-registration"})


def check_manifest_drift(manifest: dict | None = None, steps: tuple[Step, ...] = STEPS) -> list[str]:
    """Problems joining the manifest to the steps; empty means one source of truth holds."""
    manifest = _read_json(manifest_path()) if manifest is None else manifest
    entries = manifest_entry_ids(manifest)
    claimed: set[str] = set()
    problems: list[str] = []
    for step in steps:
        if not step.implements and not step.exempt:
            problems.append(f"step {step.id} implements no manifest entry and states no exemption")
        for ref in step.implements:
            if ref.endswith(":*"):
                matched = {e for e in entries if e.startswith(ref[:-1])}
                if not matched:
                    problems.append(f"step {step.id} claims {ref} but the manifest has no such entries")
                claimed |= matched
            elif ref in entries:
                claimed.add(ref)
            elif _MANIFEST_RENAMES.get(ref) in entries:
                claimed.add(_MANIFEST_RENAMES[ref])
            elif any(alt in entries for alt in ref.split("|")):
                # Trap: `a|b` names one surface under a renamed key (upstream renamed the NotebookLM
                # MCP key); the claim holds whichever spelling this manifest carries.
                claimed |= {alt for alt in ref.split("|") if alt in entries}
            else:
                problems.append(f"step {step.id} claims {ref}, absent from the manifest")
    for entry in sorted(entries - claimed - _DEPRECATED_MANIFEST_ENTRIES):
        problems.append(f"manifest entry {entry} has no implementing step")
    return problems


# --------------------------------------------------------------------------- plan / execute


DEFAULT_MARKETPLACE = "agent-coordinator"
MARKETPLACE_SLUG = "dbc-oduffy/agent-coordinator"
LEGACY_MARKETPLACE = "coordinator-claude"
_PLUGIN_KEY = "coordinator@"
_LEGACY_PLUGIN_KEY = f"{_PLUGIN_KEY}{LEGACY_MARKETPLACE}"
_UNKNOWN_FLAG_RE = re.compile(r"unrecognized arguments|unknown option|unknown flag")
# 60s base + fleet_test_env.FLEET_COLLECT_TOTAL_BUDGET_S (mirrored literally: this module does
# not import coordinator_core); drift is pinned by test_engine_check_timeout_covers_fleet_collect_budget.
_ENGINE_CHECK_TIMEOUT = 60 + 240
# The --plan probe skips the fleet collection walk, so it carries only the base budget.
_PLAN_ENGINE_CHECK_TIMEOUT = 60


def _ver_tuple(v: object) -> tuple[int, ...] | None:
    try:
        return tuple(int(x) for x in str(v).strip().split("."))
    except ValueError:
        return None


def _entry_applies(e: dict, cwd: Path) -> bool:
    """A user-scope install, or a project-scope install whose projectPath contains cwd."""
    if e.get("scope") != "project":
        return True
    proj = e.get("projectPath")
    if not isinstance(proj, str):
        return False
    try:
        cwd.resolve().relative_to(Path(proj).resolve())
        return True
    except (ValueError, OSError):
        return False


def _installed_coordinator() -> tuple[bool, str | None, str | None]:
    """(present, installed version or None, marketplace name or None).

    The version is the OLDEST install that applies to this cwd (user scope plus any
    project scope containing cwd): the stalest copy the harness may load is what an
    update must reach. Never the highest across scopes -- a newer install for some
    other project says nothing about this one.

    The retired marketplace never supplies a version: beside a current install it is skipped, and alone it
    reports `(True, None, LEGACY_MARKETPLACE)`.
    """
    installed = _read_json(claude_dir() / "plugins" / "installed_plugins.json")
    plugins = installed.get("plugins")
    plugins = plugins if isinstance(plugins, dict) else installed
    cwd = Path.cwd()
    oldest, market, present = None, None, False
    for key, entries in plugins.items():
        if not (isinstance(key, str) and key.startswith(_PLUGIN_KEY)):
            continue
        present = True
        k_market = key.split("@", 1)[1]
        if market is None or market == LEGACY_MARKETPLACE:
            market = k_market
        if k_market == LEGACY_MARKETPLACE:
            continue
        for e in entries if isinstance(entries, list) else []:
            if not (isinstance(e, dict) and _entry_applies(e, cwd)):
                continue
            t = _ver_tuple(e.get("version"))
            if t and (oldest is None or t < oldest):
                oldest = t
    return present, (".".join(map(str, oldest)) if oldest else None), market


def _published_version(market: str | None) -> str | None:
    root = claude_dir() / "plugins" / "marketplaces"
    cands = [root / market] if market else []
    cands += [d for d in (sorted(root.iterdir()) if root.is_dir() else []) if d not in cands]
    for d in cands:
        data = _read_json(d / ".claude-plugin" / "plugin.json")
        if data.get("name") == "coordinator" and _ver_tuple(data.get("version")):
            return str(data["version"])
    return None


def _claude_candidates() -> list[Path]:
    """Where the claude CLI lives when PATH lacks it (a non-login SSH shell), for this OS."""
    home = Path.home()
    cands = [settings_home() / "bin" / "claude", claude_dir() / "local" / "claude",
             home / ".local" / "bin" / "claude"]
    system = platform.system()
    if system == "Windows":
        cands = [c.with_name("claude.exe") for c in cands]
        for var in ("APPDATA", "LOCALAPPDATA"):
            base = os.environ.get(var)
            if base:
                cands += [Path(base) / "npm" / "claude.cmd", Path(base) / "Programs" / "claude" / "claude.exe"]
    else:
        cands += [home / ".npm-global" / "bin" / "claude", home / ".volta" / "bin" / "claude",
                  Path("/usr/local/bin/claude")]
        if system == "Darwin":
            cands.append(Path("/opt/homebrew/bin/claude"))
    return cands


def _find_claude() -> str | None:
    """The claude CLI: PATH first, then the per-OS install locations."""
    found = shutil.which("claude")
    if found:
        return found
    return next((str(c) for c in _claude_candidates() if c.is_file() and (os.name == "nt" or os.access(c, os.X_OK))), None)


def _refresh_marketplace(market: str) -> str:
    """Pull the marketplace clone so a lagging clone cannot read as current; "" on success, else why not.

    No claude CLI is silent: step_plugin_update reports that absence as FAILED."""
    claude = _find_claude()
    if not claude:
        return ""
    rc, out = run([claude, "plugin", "marketplace", "update", market], timeout=300)
    return "" if rc == 0 else f"marketplace refresh failed: {out[-200:] or rc}"


def _clone_head(market: str) -> str | None:
    """HEAD commit of the marketplace clone, read from its .git files (no spawn)."""
    git = claude_dir() / "plugins" / "marketplaces" / market / ".git"
    try:
        head = (git / "HEAD").read_text(encoding="utf-8").strip()
        if not head.startswith("ref:"):
            return head or None
        ref = head.split(":", 1)[1].strip()
        loose = git / ref
        if loose.is_file():
            return loose.read_text(encoding="utf-8").strip() or None
        for line in (git / "packed-refs").read_text(encoding="utf-8").splitlines():
            sha, _, name = line.partition(" ")
            if name.strip() == ref:
                return sha
    except OSError:
        pass
    return None


def _user_scope_entry(market: str) -> dict | None:
    """The user-scope install record for the coordinator plugin, read explicitly (never cwd-scoped)."""
    installed = _read_json(claude_dir() / "plugins" / "installed_plugins.json")
    plugins = installed.get("plugins")
    plugins = plugins if isinstance(plugins, dict) else installed
    entries = plugins.get(f"{_PLUGIN_KEY}{market}")
    return next((e for e in entries if isinstance(e, dict) and e.get("scope", "user") == "user"), None) \
        if isinstance(entries, list) else None


def _verify_plugin_update(market: str) -> str:
    """"" when the user-scope record matches the published version and the clone HEAD, else the mismatch."""
    entry = _user_scope_entry(market)
    if entry is None:
        return "no user-scope install record for the coordinator plugin after update"
    want, head = _published_version(market), _clone_head(market)
    have, sha = entry.get("version"), entry.get("gitCommitSha")
    if want and str(have) != want:
        return f"user-scope install is {have}, published is {want}"
    if head and isinstance(sha, str) and sha and not (head.startswith(sha) or sha.startswith(head)):
        return f"user-scope install is at {sha[:12]}, marketplace clone is at {head[:12]}"
    return ""


def _engine_setup_script() -> tuple[Path | None, str]:
    """The engine's `scripts/setup.py`; a sandbox build runs this checkout's own (the pinned mirror can predate `--agent-klabauter-live-root`)."""
    bundled = _bundled_engine_root() if _SANDBOX_ENGINE_ROOT else None
    ok, root = (True, str(bundled)) if bundled else _engine_root()
    if not ok:
        return None, "engine root does not resolve"
    script = Path(root) / "scripts" / "setup.py"
    if not script.is_file():
        return None, f"{script} not found"
    return script, ""


def _plan_progress(line: str) -> None:
    """One `--plan` progress line on stderr; stdout stays the plan's one JSON document."""
    print(f"install --plan: {line}", file=sys.stderr, flush=True)


def _plan_progress_unless_flag_rejection(line: str) -> None:
    """The first plan attempt's flag rejection from an older engine is retried away; showing it would read as a failure."""
    if not (_UNKNOWN_FLAG_RE.search(line) or "--help' for usage" in line):
        _plan_progress(line)


def _engine_check(*, plan: bool = False) -> tuple[bool, str]:
    """Bounded, fail-safe `setup.py --check` against the located engine.

    Both `--plan` and apply-time checks pass `--skip-fleet-test-env` (retrying without it if an
    older engine rejects the flag); `plan=True` also streams each check line to stderr."""
    script, why = _engine_setup_script()
    if script is None:
        return False, why
    if plan:
        rc, out = run_streaming(_py(str(script), "--check", "--skip-fleet-test-env"),
                                _plan_progress_unless_flag_rejection,
                                _PLAN_ENGINE_CHECK_TIMEOUT)
        if rc != 0 and _UNKNOWN_FLAG_RE.search(out):
            rc, out = run_streaming(_py(str(script), "--check"),
                                    _plan_progress, _PLAN_ENGINE_CHECK_TIMEOUT)
    else:
        rc, out = run(_py(str(script), "--check", "--skip-fleet-test-env"), timeout=_ENGINE_CHECK_TIMEOUT)
        if rc != 0 and _UNKNOWN_FLAG_RE.search(out):
            rc, out = run(_py(str(script), "--check"), timeout=_ENGINE_CHECK_TIMEOUT)
    if rc == 0:
        return True, "engine check passed"
    failed = failing_checks(out)
    if failed:
        return False, f"engine check failed: {'; '.join(failed)}"
    return False, f"engine check exited {rc}: {out[-200:]}"


def _clip_at_word(text: str, limit: int) -> str:
    """``text`` cut at a word boundary within ``limit`` and marked, never mid-word."""
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:-") + " ..."


def failing_checks(out: str) -> list[str]:
    """`FAIL [name] detail` lines of `setup.py --check`, each as `name: detail` (detail capped)."""
    found = []
    for line in out.splitlines():
        m = re.match(r"\s*FAIL \[([^\]]+)\]\s*(.*)", line)
        if m:
            detail = m.group(2).strip()
            found.append(f"{m.group(1)}: {_clip_at_word(detail, 160)}" if detail else m.group(1))
    return found


def _plugin_drift(market: str | None) -> tuple[list[str], list[str]]:
    """(version drift, stale cache dirs) for the coordinator plugin applicable to this cwd.

    Version drift: the clone an install entry points at (`installPath`) carries a plugin.json
    version that differs from the version the install record claims. Stale cache dirs: version
    directories under plugins/cache/<market>/coordinator that no applicable record names.
    """
    installed = _read_json(claude_dir() / "plugins" / "installed_plugins.json")
    plugins = installed.get("plugins")
    plugins = plugins if isinstance(plugins, dict) else installed
    cwd = Path.cwd()
    drift, recorded = [], set()
    for key, entries in plugins.items():
        if not (isinstance(key, str) and key.startswith(_PLUGIN_KEY)):
            continue
        for e in entries if isinstance(entries, list) else []:
            if not (isinstance(e, dict) and _entry_applies(e, cwd)):
                continue
            rec = str(e.get("version") or "")
            recorded.add(rec)
            ip = e.get("installPath")
            if not isinstance(ip, str):
                continue
            on_disk = _read_json(Path(ip) / ".claude-plugin" / "plugin.json")
            disk_v = on_disk.get("version")
            if on_disk.get("name") == "coordinator" and disk_v and str(disk_v) != rec:
                drift.append(f"install record says {rec or 'no version'} but {ip} is {disk_v}")
    stale: list[str] = []
    cache = claude_dir() / "plugins" / "cache" / (market or DEFAULT_MARKETPLACE) / "coordinator"
    if cache.is_dir():
        stale = sorted(d.name for d in cache.iterdir() if d.is_dir() and d.name not in recorded)
    return drift, stale


def live_plugin_root() -> Path | None:
    """The plugin root that is live on this box when a DoE tree delivers it, else None: the
    `.coordinator-plugin-root` breadcrumb, else the `coordinator/` dir of the DoE tree the machine
    evidence names. Mirrors `codex_spawn_env.live_plugin_root`, which the Codex skills projection tries first."""
    doctrine = doctrine_root()
    if doctrine is not None:
        return doctrine
    tree = doe_tree_from_evidence()
    return tree / "coordinator" if tree is not None else None


def _plugin_json_version(root: Path) -> str:
    version = _read_json(root / ".claude-plugin" / "plugin.json").get("version")
    return str(version) if version else ""


def _older_cache_dirs(live: Path | None) -> list[Path]:
    """Plugin copies under `<claude_dir>/plugins` the Codex projection could read that are older than
    the live root: every `cache/<market>/coordinator/<version>` dir and every `marketplaces/<market>` copy
    carrying a codex-core-skills list. With the live version unreadable every such copy counts as older;
    a copy whose own version cannot be read never does. The retired marketplace is left out: it is named, never pruned. Empty when no live root exists."""
    if live is None:
        return []
    plugins = claude_dir() / "plugins"
    live_ver = _ver_tuple(_plugin_json_version(live)) if _plugin_json_version(live) else None
    candidates: list[tuple[Path, str]] = []
    cache = plugins / "cache"
    if cache.is_dir():
        for market in sorted(p for p in cache.iterdir() if p.is_dir() and p.name != LEGACY_MARKETPLACE):
            base = market / "coordinator"
            if base.is_dir():
                candidates += [(d, d.name) for d in sorted(base.iterdir()) if d.is_dir()]
    mkts = plugins / "marketplaces"
    if mkts.is_dir():
        for d in sorted(p for p in mkts.iterdir() if p.is_dir() and p.name != LEGACY_MARKETPLACE):
            for root in (d / "coordinator", d):
                if (root / "skills" / "codex-core-skills.txt").is_file():
                    candidates.append((root, _plugin_json_version(root)))
                    break
    older = []
    for path, ver in candidates:
        if os.path.normcase(os.path.normpath(path)) == os.path.normcase(os.path.normpath(live)):
            continue
        have = _ver_tuple(ver) if ver else None
        if live_ver is None or (have is not None and have < live_ver):
            older.append(path)
    return older


def detect_track(*, plan: bool = False) -> dict:
    """Which path the install takes: fresh | update | repair.

    fresh  : no coordinator plugin installed and no DoE doctrine provisioned. A DoE box (the
             `.coordinator-plugin-root` breadcrumb names a live directory) with no plugin registry
             entry is update (engine healthy) or repair, never fresh, and takes no plugin step.
    update : installed and the published (marketplace plugin.json) version is newer, or the
             install record lags the clone it points at (plugin version drift); versions
             that cannot be read never count as newer.
    repair : installed, not known-newer, but the engine check fails (or the engine cannot be located).
             Version drift still adds plugin_update: repair never masks it.
    update (reason "already current"): installed, current and engine healthy; there is no fourth
             track value. Steps drop plugin_update but keep engine_setup + engine_check: every
             update carries the engine re-run, so the contract has one shape per track.
    `plugin_drift` / `stale_plugin_cache` are reported on every track. Stale cache dirs are
    reported, never a step on an update (a plugin update does not prune them); on a box with a live
    DoE plugin root, copies older than that root are listed too (`plugins/`-relative paths), and the
    repair track carries `plugin_cache_prune` to remove the cache ones.
    """
    configure = [s.id for s in STEPS]
    engine_check = (lambda: _engine_check(plan=True)) if plan else _engine_check
    present, have, market = _installed_coordinator()
    drift: list[str] = []
    stale: list[str] = []
    doctrine = doctrine_root()
    doe_box = doe_tree_from_evidence() is not None
    author_box = doctrine is not None or doe_box or _manifest_bearing_content_root() is not None
    legacy_only = present and market == LEGACY_MARKETPLACE
    legacy_regs = _legacy_coordinator_claude_registrations() if author_box else []
    leftover = [] if legacy_regs else _registered_legacy_plugin()
    if (not present or legacy_only) and doctrine is not None:
        ok, detail = engine_check()
        track = "update" if ok else "repair"
        reason = (f"DoE box: doctrine provisioned at {doctrine} (no plugin registry entry); "
                  + ("already current" if ok else detail))
        steps = ["engine_setup", "engine_check", *configure]
    elif not present or legacy_only:
        track, reason, steps = "fresh", "no coordinator plugin installed", ["plugin_install", *configure]
        if present:
            reason = (f"legacy {_LEGACY_PLUGIN_KEY} plugin is not used any more; "
                      f"reinstall as coordinator@{DEFAULT_MARKETPLACE}")
        if doe_box:
            reason += "; DoE box: coordinator is delivered by the DoE checkout, so no plugin is registered by design"
    else:
        refresh_note = _refresh_marketplace(market or DEFAULT_MARKETPLACE)
        want = _published_version(market)
        drift, stale = _plugin_drift(market)
        update_steps = ["plugin_update", "engine_setup", "engine_check", *configure]
        if have and want and _ver_tuple(want) > _ver_tuple(have):
            track, reason = "update", f"published {want} is newer than installed {have}"
            steps = update_steps
        else:
            ok, detail = engine_check()
            if not ok:
                track, reason = "repair", detail
                steps = update_steps if drift else ["engine_setup", "engine_check", *configure]
            elif drift:
                track, reason, steps = "update", "plugin version drift", update_steps
            else:
                track, reason = "update", "already current"
                steps = ["engine_setup", "engine_check", *configure]
        if drift:
            note = "plugin version drift: " + "; ".join(drift)
            reason = note if reason == "plugin version drift" else f"{reason}; {note}"
        if stale:
            reason += f"; stale plugin cache dirs: {', '.join(stale)}"
        if refresh_note:
            reason += f"; {refresh_note}"
    older = _older_cache_dirs(live_plugin_root())
    if older:
        plugins = claude_dir() / "plugins"
        market_cache = plugins / "cache" / (market or DEFAULT_MARKETPLACE) / "coordinator"
        listed = {market_cache / n for n in stale}
        extra = [p.relative_to(plugins).as_posix() for p in older if p not in listed]
        if extra:
            stale = sorted({*stale, *extra})
            reason += f"; plugin copies older than the live root: {', '.join(extra)}"
        if track == "repair" and any(p.parent.parent.parent == plugins / "cache" for p in older) \
                and "plugin_cache_prune" not in steps:
            at = steps.index("engine_check") + 1 if "engine_check" in steps else 0
            steps = [*steps[:at], "plugin_cache_prune", *steps[at:]]
    if legacy_regs:
        reason += f"; legacy {_LEGACY_PLUGIN_KEY} registration pending retirement"
    elif leftover:
        reason += (f"; the old {_LEGACY_PLUGIN_KEY} plugin is still registered and must be removed: "
                   f"claude plugin uninstall {_LEGACY_PLUGIN_KEY}")
    return {"track": track, "track_reason": reason, "track_steps": steps,
            "doe_box": doe_box, "plugin_drift": drift, "stale_plugin_cache": stale}


def _step_plugin_install_sandbox(ctx: Ctx) -> StepResult:
    """Install the published plugin under CLAUDE_CONFIG_DIR through the claude CLI, from the mirror when answered."""
    claude = _find_claude()
    if not claude:
        return _fail("host", "claude CLI not found on PATH or at a known install location",
                     "install the claude CLI, then re-run the sandbox build")
    market = ctx.answers.get("plugin_market") or DEFAULT_MARKETPLACE
    source = ctx.answers.get("plugin_mirror") or MARKETPLACE_SLUG
    rc, out = run([claude, "plugin", "marketplace", "add", source], timeout=300)
    if rc != 0:
        return _fail_run("load", rc, f"marketplace add {source} exited {rc}: {out[-300:]}")
    rc, out = run([claude, "plugin", "install", f"coordinator@{market}"], timeout=300)
    if rc != 0:
        return _fail_run("load", rc, f"plugin install coordinator@{market} exited {rc}: {out[-300:]}")
    entry = _user_scope_entry(market)
    if entry is None:
        return _fail("load", f"plugin install exited 0 but {claude_dir() / 'plugins' / 'installed_plugins.json'} "
                             f"has no user-scope coordinator@{market} entry")
    if isinstance(entry.get("installPath"), str) and Path(entry["installPath"]).is_dir():
        os.environ["CLAUDE_PLUGIN_ROOT"] = entry["installPath"]
    return StepResult(RAN, f"installed coordinator@{market} from {source}")


def step_plugin_install(ctx: Ctx) -> StepResult:
    if ctx.sandbox:
        return _step_plugin_install_sandbox(ctx)
    if doe_tree_from_evidence():
        return StepResult(INHERITED, "DoE box: the DoE checkout delivers coordinator, no plugin to install")
    return StepResult(SKIPPED, "plugin install is a harness action this script cannot perform",
                      f"run: /plugin marketplace add {MARKETPLACE_SLUG}, then /plugin install coordinator@{DEFAULT_MARKETPLACE}, then restart and re-run the install")


def step_plugin_update(ctx: Ctx) -> StepResult:
    claude = _find_claude()
    if not claude:
        return _fail("load", "claude CLI not found on PATH or at a known install location",
                     f"run: /plugin update coordinator@{DEFAULT_MARKETPLACE}")
    _, _, market = _installed_coordinator()
    market = market or DEFAULT_MARKETPLACE
    rc, out = run([claude, "plugin", "update", f"coordinator@{market}"], timeout=300)
    if rc == 0:
        if mismatch := _verify_plugin_update(market):
            return _fail("load", f"plugin update exited 0 but did not land: {mismatch}",
                         f"run: claude plugin marketplace update {market}, then claude plugin update coordinator@{market}")
        ctx.restart_needed = True
        return StepResult(RAN, out[-300:] or "updated")
    return _fail_run("load", rc, out[-300:] or "updated", f"run: /plugin update coordinator@{market}")


def step_plugin_cache_prune(ctx: Ctx) -> StepResult:
    """Remove the marketplace-cache version dirs older than the live DoE root; marketplace clones stay (the harness owns them)."""
    plugins = claude_dir() / "plugins"
    cache = plugins / "cache"
    live = live_plugin_root()
    older = _older_cache_dirs(live)
    # an unreadable live version makes every copy "older" for listing; never delete on that guess
    prunable = live is not None and bool(_plugin_json_version(live))
    doomed = [p for p in older if prunable and p.parent.parent.parent == cache]
    kept = [p.relative_to(plugins).as_posix() for p in older if p not in doomed]
    removed, errors = [], []
    for path in doomed:
        try:
            shutil.rmtree(path)
            removed.append(path.relative_to(plugins).as_posix())
        except OSError as exc:
            errors.append(f"{path}: {exc}")
    if errors:
        return _fail("host", "could not remove stale plugin cache: " + "; ".join(errors),
                     "remove those directories by hand, then re-run the install")
    detail = f"removed {', '.join(removed)}" if removed else "no stale plugin cache"
    return StepResult(RAN if removed else INHERITED, detail + (f"; left {', '.join(kept)} (harness-owned)" if kept else ""))


_FAIL_LINE_RE = re.compile(r"^FAIL \[([^\]]+)\]", re.M)


def step_engine_setup(ctx: Ctx) -> StepResult:
    script, why = _engine_setup_script()
    if script is None:
        return _fail("load", why, "clone the engine as a sibling of this plugin clone and register it: machine-local set repos.agent_klabauter <path>")
    rc, out = run(_py(str(script), "--i-am-agent", *_skip_hosts_args(ctx.answers)), timeout=600)
    detail = out.splitlines()[-1] if out else f"exited {rc}"
    if rc == 0:
        lines = out.splitlines()
        summary = next((line for line in reversed(lines)
                        if line.startswith("===") and " setup: complete ===" in line), None)
        if summary is None:
            summary = next((line for line in reversed(lines) if line.startswith("PASS")), "engine setup exited 0")
        identity = [
            line for line in lines
            if line.startswith("PASS [identity]")
            or (line.startswith("[ADVISORY]") and
                any(marker in line for marker in ("coordinator.machine_slug", "coordinator.contributor_slug", "identity registry")))
            or line.strip().startswith(("Runtime will fall back to live resolution", "compute_machine()/compute_contributor()", "(hostname / git config user.email)"))
        ]
        return StepResult(RAN, "\n".join([summary, *(line for line in identity if line != summary)]))
    failed = _FAIL_LINE_RE.findall(out)
    ctx.engine_setup_device_only = bool(failed) and set(failed) == {"unimatrix-device"}
    ctx.failed_hosts = parse_hosts_line(out)
    return _fail_run("load", rc, detail)


def step_engine_check(ctx: Ctx) -> StepResult:
    ok, detail = _engine_check()
    if ok:
        return StepResult(RAN, detail)
    # "exited N" is the no-verdict path: the check crashed or timed out, so a retry can differ.
    return _fail("self-test", detail, retryable=detail.startswith("engine check exited"))


# Who runs each track step. A human step names the exact command the agent hands over; the agent
# never runs that step itself.
TRACK_STEP_RUNNERS = {
    "plugin_install": {"runner": "human", "handover": f"/plugin marketplace add {MARKETPLACE_SLUG}, then /plugin install coordinator@{DEFAULT_MARKETPLACE}"},
    "plugin_update": {"runner": "agent", "handover": None},
    "grok_plugin_install": {"runner": "human", "handover": f"grok plugin install <{DEFAULT_MARKETPLACE} clone> --trust"},
    "engine_setup": {"runner": "agent", "handover": None},
    "engine_check": {"runner": "agent", "handover": None},
    "plugin_cache_prune": {"runner": "agent", "handover": None},
}


_DOE_PLUGIN_INSTALL_RUNNER = {"runner": "agent", "handover": None}


def track_step_runners(steps: list[str], doe_box: bool = False) -> list[dict]:
    return [{"id": i, **(_DOE_PLUGIN_INSTALL_RUNNER if doe_box and i == "plugin_install" else TRACK_STEP_RUNNERS[i])}
            for i in steps if i in TRACK_STEP_RUNNERS]


TRACK_STEP_FNS = {"plugin_install": step_plugin_install, "plugin_update": step_plugin_update,
                  "engine_setup": step_engine_setup, "engine_check": step_engine_check,
                  "plugin_cache_prune": step_plugin_cache_prune}


def mode_policy(mode: str | None) -> dict:
    kind, note = _MODE_ADAPTATION.get(mode or "", ("extras_on", "Permission mode unknown: recommended defaults apply."))
    return {
        "permission_mode": mode,
        "extras": "presumed" if kind == "extras_on" else "asked",
        "note": note,
        "shift_tab_nudge": (mode in _NUDGE_MODES) if mode else False,
        "nudge_text": "Auto mode asks only about heavyweight actions; press shift-tab to switch. Said once."
        if mode in _NUDGE_MODES else None,
        "paths": {
            "express": "take every recommended default and run",
            "custom": "walk the decisions in order in plain language, one at a time",
        },
    }


PLAN_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _fresh_plan_id() -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + secrets.token_hex(3)


def _codex_backup_covers() -> list[tuple[str, Path]]:
    profile = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    return [(f"codex/{name}", profile / name) for name in
            ("AGENTS.md", "AGENTS.override.md", "config.toml", "hooks.json", "rules/unimatrix.rules")]


def _host_slot_covers() -> list[tuple[str, Path]]:
    """trap: named host-slots/<host>/..., never codex/: take_backup reads an existing codex/ dir as a Codex snapshot."""
    home = Path.home()
    codex = Path(os.environ.get("CODEX_HOME") or home / ".codex")
    grok = Path(os.environ.get("GROK_HOME") or home / ".grok")
    vibe = Path(os.environ["VIBE_HOME"]) if os.environ.get("VIBE_HOME") else home / ".vibe"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    muse = Path(xdg) / "muse" if xdg else home / ".config" / "muse"
    return [("host-slots/codex/AGENTS.md", codex / "AGENTS.md"),
            ("host-slots/codex/AGENTS.override.md", codex / "AGENTS.override.md"),
            ("host-slots/agy/GEMINI.md", home / ".gemini" / "GEMINI.md"),
            ("host-slots/mistral/AGENTS.md", vibe / "AGENTS.md"),
            ("host-slots/muse/AGENTS.md", muse / "AGENTS.md"),
            ("host-slots/grok/rules/coordinator-global-doctrine.md", grok / "rules" / "coordinator-global-doctrine.md")]


def _backup_covers() -> list[tuple[str, Path]]:
    """Named base configuration files covered by the planner's backup."""
    registry = Path(os.environ.get("MACHINE_LOCAL_REGISTRY_DIR") or settings_home() / "machine-local")
    return [("claude/settings.json", claude_dir() / "settings.json"),
            ("claude/CLAUDE.md", claude_dir() / "CLAUDE.md"),
            ("machine-local/registry.local.toml", registry / "registry.local.toml"),
            ("machine-local/registry.toml", registry / "registry.toml"),
            *_host_slot_covers()]


def backup_block(plan_id: str, extra=()) -> dict:
    return {"plan_id": plan_id, "path": str(settings_home() / "install-backups" / plan_id),
            "covers": [str(p) for _, p in (*_backup_covers(), *extra)]}


def _check_codex_snapshot(snapshot: Path, profile: str, covers) -> None:
    try:
        manifest = json.loads((snapshot / "snapshot.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise OSError(f"Cannot verify Codex backup profile at {snapshot}; use a fresh plan ID") from exc
    previous = manifest.get("profile") if isinstance(manifest, dict) else None
    if previous != profile:
        raise OSError(f"Codex backup at {snapshot} belongs to {previous or 'an unidentified profile'}; "
                      f"selected {profile}. Use a fresh plan ID")

    saved, absent = manifest.get("saved"), manifest.get("absent")
    if not isinstance(saved, list) or not isinstance(absent, list):
        raise OSError(f"Cannot verify Codex backup coverage at {snapshot}; use a fresh plan ID")
    for name, source in covers:
        if name == "codex/AGENTS.override.md" and name not in saved and name not in absent:
            try:
                if not source.read_text(encoding="utf-8", errors="replace").strip():
                    continue
            except FileNotFoundError:
                continue
        backed_up = name in saved
        if backed_up == (name in absent) or (backed_up and not (snapshot.parent / name).is_file()):
            raise OSError(f"Codex backup at {snapshot} cannot account for {name}; use a fresh plan ID")


def take_backup(plan_id: str, extra=()) -> list[str]:
    """Copy each existing covered file under the backup path; a file already saved under this
    plan_id is kept, so a re-apply never overwrites the pre-install copy. Returns the names saved."""
    root = settings_home() / "install-backups" / plan_id
    saved = []
    codex_snapshot = root / "codex"
    if extra:
        profile = os.path.normcase(os.path.realpath(dict(extra)["codex/AGENTS.md"].parent))
        if codex_snapshot.exists():
            _check_codex_snapshot(codex_snapshot, profile, extra)
            extra = ()
    for name, src in _backup_covers():
        dest = root / name
        if src.is_file() and not dest.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
            saved.append(name)
    if extra:
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as staging:
            snapshot = Path(staging) / "codex"
            snapshot.mkdir()
            copied, absent = [], []
            for name, src in extra:
                dest = Path(staging) / name
                if not src.is_file():
                    absent.append(name)
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dest)
                copied.append(name)
            (snapshot / "snapshot.json").write_text(
                json.dumps({"profile": profile, "saved": copied, "absent": absent}, indent=2) + "\n", encoding="utf-8")
            try:
                snapshot.rename(codex_snapshot)
            except OSError:
                if not codex_snapshot.is_dir():
                    raise
                _check_codex_snapshot(codex_snapshot, profile, extra)
            else:
                saved.extend(copied)
    return saved


# Must match the sentence inside TOUR's movement 2 verbatim; a mismatch makes the swap a silent no-op.
_OWNER_WRITE_SENTENCE = "Ask three things and write the answers into the CLAUDE.md Owner section: "
_DOE_OWNER_SENTENCE = ("Ask three things and note the answers in em-context.md, not CLAUDE.md "
                       "(on this box CLAUDE.md is derived from global doctrine and regenerated): ")


def tour() -> list[dict]:
    """TOUR, with movement 2 pointed away from the live CLAUDE.md on a DoE-derived box."""
    if not doe_tree_from_evidence():
        return list(TOUR)
    return [{**m, "text": m["text"].replace(_OWNER_WRITE_SENTENCE, _DOE_OWNER_SENTENCE)} for m in TOUR]


def answers_shape() -> dict:
    """The `--answers` document shape as `resolve_answers` accepts it."""
    risky = [s.id for s in STEPS if s.risky]
    return {
        "decision_ids": "one key per entry of `decisions`, valued as that decision's options allow",
        "launch_handbrake": "ask the human; with no answer leave the key out: the box then stays unrecorded and the run's follow-ups say so",
        "consent": {
            "type": "object of booleans keyed by risky step id",
            **{key: {
                "enrol": f"The default. Running the install is the consent; a consent.{key} of false is a skip.",
                "skip": f"Records {host} as an operator skip (`--skip-hosts`); the install still adds the managed global doctrine to a present host.",
            } for key, host in RUNTIME_HOSTS.items()},
            "other_risky_steps": "Missing or false consent skips the step.",
            "risky_step_ids": risky,
            "example": {sid: True for sid in risky},
        },
        "plan_id": "optional; the `backup.plan_id` of this plan, so the backup and the run share one id",
        "sandbox": "optional JSON true: a throwaway headless build; needs HOME, CLAUDE_CONFIG_DIR and COORDINATOR_SETTINGS_HOME set; no Unimatrix enrolment",
        "engine_root": "sandbox only: the engine checkout registered for this sandbox's settings-home",
        "plugin_market": "sandbox only: the marketplace name inside the mirror; default " + DEFAULT_MARKETPLACE,
        "plugin_mirror": "sandbox only: the marketplace source `claude plugin marketplace add` takes; default " + MARKETPLACE_SLUG,
    }


class HostRegistryUnavailable(RuntimeError):
    """The engine's host registry cannot be loaded; the message names the engine root or file."""


def plugin_hosts() -> tuple[str, ...]:
    """Registry ids with plugin_host true, loaded by file path from the resolved engine root."""
    return tuple(_load_host_registry().plugin_host_ids())


def _load_host_registry() -> "types.ModuleType":
    """The engine's host_registry module, loaded by file path from the resolved engine root."""
    ok, engine = _engine_root()
    if not ok:
        raise HostRegistryUnavailable("engine root unresolved: cannot read coordinator_core/install/host_registry.py")
    path = Path(engine) / "coordinator_core" / "install" / "host_registry.py"
    if not path.is_file():
        raise HostRegistryUnavailable(f"host registry missing under engine root {engine}: {path}")
    import importlib.util
    spec = importlib.util.spec_from_file_location("_coordinator_host_registry", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclass resolution needs the module registered
    try:
        spec.loader.exec_module(mod)
    except Exception as exc:
        sys.modules.pop(spec.name, None)
        raise HostRegistryUnavailable(f"host registry at {path} failed to load: {exc}") from exc
    return mod


def grok_plugin_registry() -> dict:
    """Is the coordinator plugin in Grok's own registry: `{"present": bool | None, "detail": str}`.

    One `grok plugin list` spawn; each output line prints a plugin id plus its local path; the
    plugin is a line whose id token (not its path) contains `coordinator`. `present` is None when the registry cannot be read.
    """
    exe = shutil.which("grok")
    if not exe:
        return {"present": None, "detail": "grok CLI not on PATH"}
    rc, out = run([exe, "plugin", "list"], timeout=30)
    if rc != 0:
        return {"present": None, "detail": f"grok plugin list exited {rc}: {out[-200:]}"}
    hit = next((ln.strip() for ln in out.splitlines() if "coordinator" in (ln.split() or [""])[0].lower()), None)
    return {"present": hit is not None, "detail": hit or "coordinator plugin not in grok plugin list"}


def _checkout_branch(root: Path) -> str | None:
    """Branch of the git checkout at `root` read from `.git/HEAD` (no spawn); `detached@<sha7>` when
    detached, None when unreadable. Follows a `.git` file (worktree or submodule) to its gitdir."""
    git = root / ".git"
    try:
        if git.is_file():
            text = git.read_text(encoding="utf-8").strip()
            if not text.startswith("gitdir:"):
                return None
            git = (root / text.partition(":")[2].strip()).resolve()
        head = (git / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    ref = "ref: refs/heads/"
    if head.startswith(ref):
        return head[len(ref):]
    return f"detached@{head[:7]}" if head else None


def _head_sha(root: Path) -> str | None:
    """Full commit sha of the checkout at `root` read from `.git` (no spawn): HEAD, else the ref it names in the
    loose ref file or packed-refs, following a `.git` file and its commondir. None when unreadable."""
    git = root / ".git"
    try:
        if git.is_file():
            text = git.read_text(encoding="utf-8").strip()
            if not text.startswith("gitdir:"):
                return None
            git = (root / text.partition(":")[2].strip()).resolve()
        common = git
        if (git / "commondir").is_file():
            common = (git / (git / "commondir").read_text(encoding="utf-8").strip()).resolve()
        head = (git / "HEAD").read_text(encoding="utf-8").strip()
        if not head.startswith("ref: "):
            return head or None
        ref = head[len("ref: "):].strip()
        for base in (git, common):
            loose = base / ref
            if loose.is_file():
                return loose.read_text(encoding="utf-8").strip() or None
        packed = common / "packed-refs"
        if packed.is_file():
            for line in packed.read_text(encoding="utf-8").splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[1] == ref and not line.startswith(("#", "^")):
                    return parts[0]
    except (OSError, UnicodeDecodeError):
        return None
    return None


SHARED_PROFILE_EFFECTS = [
    "git performance defaults set in the shared git configuration",
    "rule-class-register merge driver configured on registered repos",
    "a dot-claude link created beside the dev root on Windows",
]
_WINDOWS_ONLY_EFFECTS = frozenset({SHARED_PROFILE_EFFECTS[2]})
"""Shared-profile writes the engine refresh (scripts/setup.py) can make even on an already-current engine; listed by --plan before any apply. Hand-maintained mirror of setup.py's git-config, merge-driver and dot-claude-link steps: add an entry when setup.py gains another shared-profile write."""


def shared_profile_effects() -> list[str]:
    return [e for e in SHARED_PROFILE_EFFECTS if _is_windows() or e not in _WINDOWS_ONLY_EFFECTS]


def engine_channel() -> dict:
    """Engine checkout branch beside registry `engine.target`, with which governs. Report only:
    a mismatch is never resolved here and this installer never proposes `engine.target=main`."""
    flat = _registry_flat()
    root = str(flat.get("repos.agent_klabauter") or "").strip()
    branch = _checkout_branch(Path(root)) if root else None
    target = flat.get("engine.target")
    target = target if isinstance(target, str) and target else None
    governs = "engine.target" if target else ("checkout_branch" if branch else None)
    return {
        "checkout": root or None, "checkout_branch": branch, "engine_target": target,
        "governs": governs,
        "mismatch": bool(target and branch and branch != target),
        "note": "engine.target governs routing when set; reported only, never changed by this plan",
    }


def build_plan(permission_mode: str | None, hosts: tuple[str, ...] = ("claude",)) -> dict:
    problems = check_manifest_drift() if manifest_found() else []
    root, source = plugin_root_source()
    if source.startswith("doctrine breadcrumb"):
        source = plugin_root_resolution()[1]
    env = {"platform": platform.system(), "plugin_root": str(root),
           "plugin_root_source": source, **detect_track(plan=True)}
    ok, engine = _engine_root()
    env["selected_engine_root"] = engine if ok else None
    env["engine_target"] = _registry_flat().get("engine.target")
    env["checkout_branch"] = None
    if ok:
        git_dir = Path(engine) / ".git"
        try:
            if git_dir.is_file():
                git_dir = (Path(engine) / git_dir.read_text(encoding="utf-8").strip().removeprefix("gitdir: ")).resolve()
            head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
            env["checkout_branch"] = head.removeprefix("ref: refs/heads/") if head.startswith("ref: refs/heads/") else f"detached:{head}"
        except OSError:
            pass
    if "grok" in hosts:
        grok = grok_plugin_registry()
        env["host_plugins"] = {"grok": grok}
        if grok["present"] is not True:
            env["track_steps"] = ["grok_plugin_install", *env["track_steps"]]
    presence = step_presence(env["track"])
    recorded = _recorded_answers()
    return {
        "backup": {**backup_block(_fresh_plan_id()),
                   "on_codex_runtime_enrol": [str(path) for _, path in _codex_backup_covers()]},
        "schema": SCHEMA,
        "orientation": ORIENTATION,
        "environment": env,
        "answers_shape": answers_shape(),
        "registry_hygiene": registry_hygiene_report(),
        "engine_channel": engine_channel(),
        "shared_profile_effects": shared_profile_effects(),
        "track_step_runners": track_step_runners(env["track_steps"], env["doe_box"]),
        "mode_policy": mode_policy(permission_mode),
        "decisions": [{**decision_json(d), "answered": recorded.get(d.id)}
                      for d in build_decisions(permission_mode, track=env["track"])],
        "tour": tour(),
        "steps": [{"id": s.id, "decision": STEP_DECISION.get(s.id), "risky": s.risky, "state": presence[s.id],
                   "implements": list(s.implements) or [f"exempt: {s.exempt}"]} for s in STEPS],
        "manifest_drift": ({"ok": not problems, "problems": problems} if manifest_found() else
                           {"ok": None, "problems": [], "note": f"no install manifest under {root}; drift not checked"}),
    }


def _plugin_version() -> str | None:
    version = _read_json(plugin_root() / ".claude-plugin" / "plugin.json").get("version")
    return version if isinstance(version, str) else None


@contextlib.contextmanager
def _engine_on_path(root: str):
    """invariant: engine root and `<settings-home>/engine-site` (the engine's third-party deps) are importable inside the block."""
    added = []
    for p in (root, str(settings_home() / "engine-site")):
        if p not in sys.path and (p == root or Path(p).is_dir()):
            sys.path.insert(0, p)
            added.append(p)
    try:
        yield
    finally:
        for p in added:
            if p in sys.path:
                sys.path.remove(p)


def record_concluded(results: list[dict], optional_ids: set[str], ctx: Ctx) -> dict:
    """Stamp the setup_concluded receipt unless a required step FAILED; returns `{written, detail}`.

    A SKIPPED required step does not withhold it (maximalist's mandatory-skip gate has no analogue here).

    Like the substrate step, import coordinator_core from the resolved engine root.
    """
    blocking = [r["id"] for r in results if r["status"] in (FAILED, BLOCKED) and r["id"] not in optional_ids]
    if blocking:
        return record_withheld(f"required step failed or blocked ({', '.join(blocking)})", tuple(blocking), ctx)
    root = ctx.engine_root
    if not root:
        ok, found = _engine_root()
        root = found if ok else ""
    if not root:
        return record_withheld("engine root does not resolve", (), ctx)
    try:
        import importlib
        with _engine_on_path(root):
            state = importlib.import_module("coordinator_core.ops.coordinator_setup_state")
            stale = _sandbox_receipt_stale(state, ctx)
            if stale:
                return {"written": False, "detail": f"write failed: {stale}"}
            sha = _head_sha(Path(root))
            receipt = state.SetupReceipt(
                phases_ran=tuple(r["id"] for r in results if r["status"] in (RAN, INHERITED)),
                phases_skipped=tuple((r["id"], r["detail"]) for r in results if r["status"] == SKIPPED),
                coordinator_version=_plugin_version(),
                engine_ref=sha,
            )
            with contextlib.redirect_stdout(sys.stderr):  # the writer prints a status line; stdout is the JSON block
                rc = state.record_setup_concluded(receipt)
    except Exception as exc:  # the receipt must never abort the install block
        return {"written": False, "detail": f"write failed: {type(exc).__name__}: {exc}"}
    return {"written": rc == 0, "detail": "setup_concluded recorded" if rc == 0 else f"write failed (exit {rc})"}


def record_withheld(reason: str, blocking: tuple, ctx: Ctx) -> dict:
    """Persist a withheld run through the setup-state writer; returns `{written: False, detail}`.

    `written` stays False: no concluded receipt exists. `recorded` says whether the withheld
    record landed. Never raises; an unresolvable engine root leaves nothing recorded.
    """
    detail = f"withheld: {reason}"
    root = ctx.engine_root
    if not root:
        ok, found = _engine_root()
        root = found if ok else ""
    if not root:
        return {"written": False, "recorded": False, "detail": f"{detail}; withheld record not written (engine root does not resolve)"}
    try:
        import importlib
        with _engine_on_path(root):
            state = importlib.import_module("coordinator_core.ops.coordinator_setup_state")
            stale = _sandbox_receipt_stale(state, ctx)
            if stale:
                return {"written": False, "recorded": False, "detail": f"{detail}; withheld record failed: {stale}"}
            with contextlib.redirect_stdout(sys.stderr):
                rc = state.record_setup_withheld(reason, tuple(blocking))
    except Exception as exc:  # recording must never abort the install block
        return {"written": False, "recorded": False, "detail": f"{detail}; withheld record failed: {type(exc).__name__}: {exc}"}
    return {"written": False, "recorded": rc == 0, "detail": detail if rc == 0 else f"{detail}; withheld record failed (exit {rc})"}


def _read_withheld(ctx: Ctx) -> dict | None:
    """The persisted withheld-run record, or None (absent, or the engine root does not resolve)."""
    root = ctx.engine_root
    if not root:
        ok, found = _engine_root()
        root = found if ok else ""
    if not root:
        return None
    try:
        import importlib
        with _engine_on_path(root):
            return importlib.import_module("coordinator_core.ops.coordinator_setup_state").read_setup_withheld()
    except Exception:
        return None


def _receipt_after_only_run(results: list[dict], ctx: Ctx) -> dict:
    """The receipt for a `--only` run. When it re-ran every step an earlier run withheld on and none
    failed, setup concludes (the verifier need not repeat the whole install); a failing re-run, or one
    that skipped a withheld step, leaves the earlier record as it was."""
    prior = _read_withheld(ctx)
    if prior is None:
        return record_withheld("--only run", tuple(sorted(r["id"] for r in results)), ctx)
    ran = {r["id"] for r in results}
    still = [r["id"] for r in results if r["status"] in (FAILED, BLOCKED)]
    unrun = sorted(set(prior.get("blocking_steps") or ()) - ran)
    if still or unrun:
        why = f"still failing: {', '.join(still)}" if still else f"withheld steps not re-run: {', '.join(unrun)}"
        return {"written": False, "recorded": False, "detail": f"withheld record left as is; {why}"}
    return record_concluded(results, set(), ctx)


#: The command the closing NEXT line names; the same command scripts/setup.py closes with.
UNIMATRIX_INSTALL_COMMAND = "python3 coordinator/bin/unimatrix-install.py --install"


def _resolved_engine_root() -> str:
    ok, found = _engine_root()
    return found if ok else ""


def unimatrix_next_command(root: str = "") -> str:
    """The closing install command, absolute under `root` (the engine) when its script exists, else the bare form."""
    script = Path(root) / "coordinator" / "bin" / "unimatrix-install.py" if root else None
    if script is not None and script.is_file():
        return f"python3 {script} --install"
    return UNIMATRIX_INSTALL_COMMAND


def execute(answers: dict, only: set[str] | None = None, permission_mode: str | None = None) -> dict:
    ctx = Ctx(answers=answers, permission_mode=permission_mode, sandbox=answers.get("sandbox") is True)
    results = []
    steps: list = [Step(i, TRACK_STEP_FNS[i], exempt="track step")
                   for i in detect_track()["track_steps"] if i in TRACK_STEP_FNS]
    steps += STEPS
    plan_id = answers.get("plan_id") or _fresh_plan_id()
    consent = answers.get("consent") or {}
    extra = ()
    if codex_runtime_requested(answers) and (not only or only & {"codex_runtime", "unimatrix_device"}):
        extra = _codex_backup_covers()
    backup = backup_block(plan_id, extra)
    receipt = None
    try:
        backup["saved"] = take_backup(plan_id, extra)
    except OSError as exc:
        backup["saved"] = []
        results.append({"id": "backup", "status": FAILED, "detail": f"{type(exc).__name__}: {exc}",
                        "follow_up": "no step ran; fix the backup path and re-run", "stage": "host",
                        "retryable": False})
        steps = []
    for step in steps:
        if only and step.id not in only:
            continue
        declined = answers.get(STEP_DECISION.get(step.id, "")) == "skip"
        try:
            probe = _INHERITED_PROBES.get(step.id)
            if (step.id == "posture" and "posture" in (answers.get("inherited") or {})
                    and answers.get("operator_name") == _identity_operator_name()
                    and answers.get("launch_handbrake") == _identity_handbrake()
                    and STEP_PRESENCE["posture"]()):
                res = StepResult(INHERITED, "posture already recorded by an earlier install; identity file not rewritten",
                                 _handbrake_follow_up(answers))
            elif step.risky and not declined and consent.get(step.id) is not True and not (probe and probe()) and step.id not in RUNTIME_STEP_IDS:
                res = StepResult(SKIPPED, "consent required", f"re-run with consent.{step.id}=true")
            else:
                res = step.fn(ctx)
        except Exception as exc:  # a step must never abort the block
            res = _fail("inspection", f"{type(exc).__name__}: {exc}")
        row = {"id": step.id, "status": res.status, "detail": res.detail, "follow_up": res.follow_up}
        if res.status in (FAILED, BLOCKED):
            row.update(stage=res.stage, retryable=res.retryable)
        results.append(row)
        if (not step.optional and res.status in (FAILED, BLOCKED)
                and not (step.id == "engine_setup" and ctx.engine_setup_device_only)):
            ctx.required_engine_failures.append(f"{step.id} {res.status} ({res.stage}): {res.detail}")
        if step.id == "substrate" and res.status in (FAILED, BLOCKED):
            ctx.substrate_failed = True
    counts = {k: sum(1 for r in results if r["status"] == k) for k in (RAN, SKIPPED, INHERITED, FAILED, BLOCKED)}
    if receipt is None:
        receipt = (record_concluded(results, {s.id for s in steps if s.optional}, ctx) if not only
                   else _receipt_after_only_run(results, ctx))
    return {
        "schema": "coordinator-install-result/1",
        "backup": backup,
        "steps": results,
        "summary": counts,
        "receipt": receipt,
        "tour": tour() if answers.get("orientation") == "tour-now" else [],
        "added_extras": [f"{e}: added; say the word to remove" for e in ctx.extras],
        "restart_needed": ctx.restart_needed,
        "next_session": ctx.next_session,
        "follow_ups": [r["follow_up"] for r in results if r["follow_up"]],
        "unimatrix_next": unimatrix_next_command(ctx.engine_root or _resolved_engine_root()),
    }


def render_text(block: dict) -> str:
    lines = [f"{r['status']:<9} {r['id']:<22} {r['detail']}" for r in block["steps"]]
    receipt = block.get("receipt")
    if receipt:
        lines.append(f"{'RECEIPT':<9} {'setup_concluded':<22} {receipt['detail']}")
    lines += [f"ADDED     {e}" for e in block["added_extras"]]
    lines += [f"NEXT      {f}" for f in block["follow_ups"]]
    if block.get("unimatrix_next"):
        lines.append(f"NEXT      a normal install enrols this device in Unimatrix; add an agent app with: {block['unimatrix_next']} --hosts <host>")
    for t in block.get("tour", []):
        lines.append(f"TOUR {t['movement']}   {t['title']}: {t['text']}")
    lines.append("restart needed: " + ("yes" if block["restart_needed"] else "no"))
    return "\n".join(lines)


def _ask(prompt: str, stdin, stdout) -> str | None:
    """One line from `stdin`, or None at end of input."""
    stdout.write(prompt)
    stdout.flush()
    line = stdin.readline()
    return None if line == "" else line.strip()


def _describe_option(did: str, option: str) -> tuple[str, str]:
    """(value, label) for an option; posture options carry their value before the colon."""
    if did == "posture":
        value, _, label = option.partition(": ")
        return value, f"{value}: {label}"
    return option, option


def _identity_operator_name() -> str | None:
    """The `operator_name` an earlier install recorded in the identity file: a name already set, so not asked again."""
    try:
        text = (claude_dir() / "coordinator-identity.yaml").read_text(encoding="utf-8")
    except OSError:
        return None
    m = re.search(r"^operator_name:[ \t]*['\"]?([^'\"\n#]*?)['\"]?[ \t]*$", text, re.MULTILINE)
    return (m.group(1).strip() or None) if m else None


def inherited_posture_line(value: str) -> str:
    """The one line naming a posture applied from an earlier install, so the inherit is never silent."""
    return (f"posture: {value} (recorded by an earlier install; "
            "pass --answers '{\"posture\":\"...\"}' to change)")


def _identity_posture() -> str | None:
    """The `engagement_posture` an earlier install recorded in the identity file; applied only visibly, never silently."""
    try:
        text = (claude_dir() / "coordinator-identity.yaml").read_text(encoding="utf-8")
    except OSError:
        return None
    m = re.search(r"^engagement_posture:\s*['\"]?([\w-]+)", text, re.MULTILINE)
    return m.group(1) if m and m.group(1) in POSTURE_OPTIONS else None


def _identity_handbrake() -> str | None:
    """The `launch_handbrake` answer (`yes`/`no`) in the identity file, read as the launchers' `_launch_defaults` reads it."""
    try:
        text = (claude_dir() / "coordinator-identity.yaml").read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    m = re.search(r"^launch_handbrake:[ \t]*['\"]?([^'\"\s#]*)", text, re.MULTILINE)
    return {"yes": "yes", "true": "yes", "no": "no", "false": "no"}.get(m.group(1).lower()) if m else None


def _orientation_recorded() -> str:
    """Detail when the setup-state receipt records the orientation tour as started or completed, else ''."""
    try:
        text = (claude_dir() / "coordinator-setup-state.yaml").read_text(encoding="utf-8")
    except OSError:
        return ""
    m = re.search(r"^orientation_(started|completed)_at:[ \t]*['\"]?\S", text, re.MULTILINE)
    return f"orientation {m.group(1)} per the setup-state receipt" if m else ""


def _posture_recorded() -> str:
    posture = _identity_posture()
    return f"posture {posture} recorded in coordinator-identity.yaml" if posture else ""


def _claude_md_seeded() -> str:
    """Detail when the config-home CLAUDE.md carries content (seeded or hand-authored), else ''."""
    try:
        text = (claude_dir() / "CLAUDE.md").read_text(encoding="utf-8")
    except OSError:
        return ""
    return "CLAUDE.md present" if text.strip() else ""


def _status_line_wired() -> str:
    status_line = (_read_json(claude_dir() / "settings.json").get("statusLine") or {})
    command = status_line.get("command") if isinstance(status_line, dict) else None
    return "statusLine already wired" if isinstance(command, str) and _is_coordinator_status_line(command) else ""


def _hooks_delivered() -> str:
    """Detail when hooks have a positive delivery signal: the generation marker or an enabled coordinator plugin."""
    if (claude_dir() / ".coordinator-hooks-enabled").exists():
        return "hooks marker present"
    enabled = _read_json(claude_dir() / "settings.json").get("enabledPlugins")
    on = isinstance(enabled, dict) and any(k.startswith("coordinator@") and v for k, v in enabled.items())
    return "plugin delivers the hooks" if on else ""


def _enrolled_hosts() -> set[str]:
    """Hosts the Unimatrix enrolment recorded under `<settings-home>/unimatrix/enrolled-source.json`."""
    try:
        data = json.loads((settings_home() / "unimatrix" / "enrolled-source.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {k for k, v in data.items() if isinstance(v, str) and v} if isinstance(data, dict) else set()


def _host_enrolled(host: str) -> Callable[[], str]:
    return lambda: f"{host} enrolled per the Unimatrix record" if host in _enrolled_hosts() else ""


def _device_enrolled() -> str:
    return "device enrolled per the Unimatrix record" if _enrolled_hosts() else ""


#: Step id -> probe returning a detail naming the recorded artifact ('' when the step still has work to do).
#: Presence relabels a step in the plan; it never removes one from the run.
STEP_PRESENCE: dict[str, Callable[[], str]] = {
    "orientation": _orientation_recorded,
    "posture": _posture_recorded,
    "claude_md_seed": _claude_md_seeded,
    "status_lines": _status_line_wired,
    "hooks_marker": _hooks_delivered,
    "unimatrix_device": _device_enrolled,
    **_INHERITED_PROBES,
    **{step: _host_enrolled(host) for step, host in RUNTIME_HOSTS.items()},
}

#: Present steps that re-run idempotently on an update; every other present step is an operator choice already made.
_REPLAYED_STEPS = frozenset({"status_lines", "hooks_marker", "unimatrix_device", *RUNTIME_STEP_IDS})


def step_presence(track: str | None = None) -> dict[str, str]:
    """Step id -> `new` | `update` | `unchanged` for every step in STEPS.

    new: the track is fresh, or the step's probe finds no recorded artifact. update: present and re-run
    idempotently (engine/substrate class, or a step without a probe on an installed box). unchanged: present
    and an operator choice already made. No step is dropped from the run.
    """
    track = track or detect_track(plan=True)["track"]
    states: dict[str, str] = {}
    for s in STEPS:
        probe = STEP_PRESENCE.get(s.id)
        if track == "fresh" or (probe is not None and not probe()):
            states[s.id] = "new"
        elif probe is None or s.id in _REPLAYED_STEPS:
            states[s.id] = "update"
        else:
            states[s.id] = "unchanged"
    return states


def _recorded_answers() -> dict[str, dict]:
    """Decision id -> `{"value", "source"}` for each decision the box's own records already answer."""
    answers: dict[str, dict] = {}
    if posture := _identity_posture():
        answers["posture"] = {"value": posture, "source": "coordinator-identity.yaml"}
    if name := _identity_operator_name():
        answers["operator_name"] = {"value": name, "source": "coordinator-identity.yaml"}
    if handbrake := _identity_handbrake():
        answers["launch_handbrake"] = {"value": handbrake, "source": "coordinator-identity.yaml"}
    if _orientation_recorded():
        answers["orientation"] = {"value": "later", "source": "coordinator-setup-state.yaml"}
    if _claude_home_repo_inherited():
        answers["track_claude_home"] = {"value": "init", "source": "config-home git repository"}
    return answers


def _ask_decision(d: Decision, stdin, stdout, default: object, refuse_eof: bool = False) -> object | None:
    """Ask one decision; the answer, or None to keep `default`. SystemExit at end of input with no
    default, or whenever `refuse_eof` (an end of input is no answer from the human)."""
    free_text = list(d.options) == ["<free text>"]
    stdout.write(f"\n{d.question}\n{d.why}\n")
    choices = [_describe_option(d.id, o) for o in d.options] if not free_text else []
    for i, (_, label) in enumerate(choices, 1):
        stdout.write(f"  {i}. {label}\n")
    default_hint = f" [{default}]" if default is not None else ""
    while True:
        reply = _ask(f"> {'number or name' if choices else 'answer'}{default_hint}: ", stdin, stdout)
        if reply is None or (reply == "" and default is not None):
            if default is None or (reply is None and refuse_eof):
                raise SystemExit(f"no answer for required question ({d.id}): {d.question}")
            return None
        if free_text:
            if reply:
                return reply
            continue
        values = [v for v, _ in choices]
        picked = values[int(reply) - 1] if reply.isdigit() and 0 < int(reply) <= len(values) else reply
        if picked in values:
            return picked
        stdout.write(f"  choose one of: {', '.join(values)}\n")


def ask_extras(permission_mode: str | None, stdin, stdout) -> tuple[dict, dict]:
    """The one numbered optional-extras questionnaire: (answers, consent).

    Each item prints what `n` leaves out; a probe-INHERITED item asks nothing. An accepted
    (answered or defaulted yes) item granting a risky step is that step's consent.
    """
    defaults = {d.id: d.default for d in build_decisions(permission_mode)}
    items = [e for e in OPTIONAL_EXTRAS if e.id in defaults]
    stdout.write(f"\nOptional extras: {len(items)} questions. Enter takes the default shown; `n` skips the item.\n")
    answers: dict = {}
    consent: dict = {}
    risky = {s.id for s in STEPS if s.risky}
    for n, e in enumerate(items, 1):
        stdout.write(f"\n{n}. {e.prompt}\n   n leaves out: {e.leaves_out}\n")
        probe = _INHERITED_PROBES.get(e.step) or STEP_PRESENCE.get(e.step)
        if probe and (detail := probe()):
            stdout.write(f"   already in place ({detail}); not asked\n")
            answers[e.id] = e.accept
            continue
        yes_by_default = defaults[e.id] == e.accept
        while True:
            reply = (_ask(f"> [{'Y/n' if yes_by_default else 'y/N'}]: ", stdin, stdout) or "").lower()
            if reply in ("", "y", "yes", "n", "no"):
                break
            stdout.write("  answer y or n\n")
        accepted = yes_by_default if reply == "" else reply in ("y", "yes")
        answers[e.id] = e.accept if accepted else e.decline
        if accepted and e.step in risky:
            consent[e.step] = True
    return answers, consent


def _ask_handbrake(stdin, stdout) -> str | None:
    """`yes`, `no` (Enter included), or None at end of input: no human answered, so nothing is recorded."""
    stdout.write(f"\n{HANDBRAKE_QUESTION}\n{HANDBRAKE_WHY}\n")
    while (reply := _ask("> [y/N]: ", stdin, stdout)) is not None:
        if reply.lower() in ("", "n", "no"):
            return "no"
        if reply.lower() in ("y", "yes"):
            return "yes"
        stdout.write("  answer y or n\n")
    return None


def walk_decisions(permission_mode: str | None, stdin, stdout, custom: bool) -> dict:
    """Ask on `stdin` in plain language: posture first, then the questions with no default
    (express) or every other decision (custom), then the extras questionnaire, then the handbrake
    unless its answer is recorded."""
    recorded = _recorded_answers()
    if "orientation" not in recorded:
        stdout.write(ORIENTATION + "\n\n")
    raw: dict = {}
    extra_ids = {e.id for e in OPTIONAL_EXTRAS}
    decisions = build_decisions(permission_mode)
    posture = next(d for d in decisions if d.id == "posture")
    if "posture" in recorded:
        raw["posture"] = recorded["posture"]["value"]
        stdout.write(inherited_posture_line(raw["posture"]) + "\n")
    else:
        raw["posture"] = _ask_decision(posture, stdin, stdout, None, refuse_eof=True)
    for d in decisions:
        if d.id in recorded and d.id not in ("posture", "orientation"):
            raw[d.id] = recorded[d.id]["value"]
        if d.id in ("posture", "launch_handbrake") or d.id in extra_ids or d.id in recorded:
            continue
        free_text = list(d.options) == ["<free text>"]
        if not custom and (d.default is not None or not free_text):
            continue
        picked = _ask_decision(d, stdin, stdout, d.default)
        if picked is not None:
            raw[d.id] = picked
    extra_answers, consent = ask_extras(permission_mode, stdin, stdout)
    raw.update(extra_answers)
    if "launch_handbrake" not in raw and (handbrake := _ask_handbrake(stdin, stdout)):
        raw["launch_handbrake"] = handbrake
    if consent:
        raw["consent"] = consent
    return raw


def _stdin_can_answer() -> bool:
    """A TTY can answer a prompt; a pipe, redirect or erroring `isatty` cannot."""
    try:
        return bool(sys.stdin is not None and sys.stdin.isatty())
    except (AttributeError, ValueError, OSError):
        return False


def _load_answers(spec: str | None) -> dict:
    if not spec:
        return {}
    text = spec.strip()
    if not text.startswith("{"):
        text = Path(spec).read_text(encoding="utf-8")
    obj = json.loads(text)
    if not isinstance(obj, dict):
        raise ValueError("answers must be a JSON object keyed by decision id")
    return obj


def runtime_requested(answers: dict, key: str) -> bool:
    """Whether `key`'s host is enrolled: `enrol` (the default) unless answered `skip` or consent.<key> is false. No prompt, no write."""
    choice = answers.get(key, "enrol")
    if choice not in ("enrol", "skip"):
        raise ValueError(f"{key}: unsupported answer {choice!r}; expected enrol or skip")
    consent = answers.get("consent")
    if consent is not None and not isinstance(consent, dict):
        raise ValueError("consent must be an object of booleans keyed by risky step id")
    granted = True
    if consent and key in consent:
        granted = consent[key]
        if not isinstance(granted, bool):
            raise ValueError(f"consent.{key} must be JSON true or false, not {granted!r}")
    return choice == "enrol" and granted


def codex_runtime_requested(answers: dict) -> bool:
    return runtime_requested(answers, "codex_runtime")


def agy_runtime_requested(answers: dict) -> bool:
    return runtime_requested(answers, "agy_runtime")


def grok_runtime_requested(answers: dict) -> bool:
    return runtime_requested(answers, "grok_runtime")


def muse_runtime_requested(answers: dict) -> bool:
    return runtime_requested(answers, "muse_runtime")


def vibe_runtime_requested(answers: dict) -> bool:
    return runtime_requested(answers, "vibe_runtime")


def skipped_runtime_hosts(answers: dict) -> list[str]:
    """Host ids the operator skipped, in registry order: the `--skip-hosts` value. A defaulted answer is never a skip."""
    return [host for key, host in RUNTIME_HOSTS.items() if not runtime_requested(answers, key)]


def main(argv: list[str] | None = None) -> int:
    """CLI entry; a sandbox run's engine pin and CLAUDE_HOME override end with the call."""
    global _SANDBOX_ENGINE_ROOT, _INTERACTIVE_WALK
    prior_root, prior_home = _SANDBOX_ENGINE_ROOT, os.environ.get("CLAUDE_HOME")
    try:
        return _main(argv)
    finally:
        _SANDBOX_ENGINE_ROOT = prior_root
        _INTERACTIVE_WALK = False
        if prior_home is None:
            os.environ.pop("CLAUDE_HOME", None)
        else:
            os.environ["CLAUDE_HOME"] = prior_home


def _main(argv: list[str] | None = None) -> int:
    global _INTERACTIVE_WALK
    ap = argparse.ArgumentParser(prog="coordinator-install", description=__doc__.splitlines()[0])
    ap.add_argument("--plan", action="store_true", help="print every decision as JSON; mutate nothing")
    ap.add_argument("--answers", help="answers JSON file path or inline object")
    ap.add_argument("--non-interactive", action="store_true", help="use declared defaults")
    ap.add_argument("--i-am-agent", action="store_true", help="emit the full plan for the agent to answer")
    ap.add_argument("--express", action="store_true",
                    help="human path (the default on a terminal): posture, then what has no default, then the extras questionnaire")
    ap.add_argument("--custom", action="store_true",
                    help="human path: walk the decisions one at a time on stdin")
    ap.add_argument("--check-drift", action="store_true", help="fail when manifest and steps disagree")
    ap.add_argument("--only", help="comma-separated step ids to run")
    ap.add_argument("--permission-mode", default=os.environ.get("COORDINATOR_PERMISSION_MODE"),
                    help="harness permission_mode from hook input; adapts defaults")
    ap.add_argument("--format", choices=("json", "text"), default="json")
    ap.add_argument("--engine-root", help="engine checkout to register as repos.agent_klabauter (cold box)")
    ap.add_argument("--engine-target", choices=ENGINE_TARGETS, help="engine channel to register as engine.target")
    ap.add_argument("--host", action="append",
                    help="host whose own plugin registry the plan probes (repeatable; claude is always probed); "
                         "valid ids are the registry's plugin hosts")
    args = ap.parse_args(argv)
    # Registry discovery can import coordinator_core before any step runs.
    # A later path change cannot replace an already imported package.
    if own_root := _bundled_engine_root():
        sys.path.insert(0, str(own_root))
    if args.host:
        try:
            valid = plugin_hosts()
        except HostRegistryUnavailable as exc:
            print(json.dumps({"error": f"--host: {exc}"}), file=sys.stderr)
            return 2
        bad = [h for h in args.host if h not in valid]
        if bad:
            ap.error(f"argument --host: invalid choice: {bad[0]!r} (choose from {', '.join(valid)})")

    raw = None
    engine_root_arg = args.engine_root
    if args.answers:
        try:
            early = _load_answers(args.answers)
        except (OSError, ValueError):
            early = {}  # the bad-answers refusal below reports it
        if early.get("sandbox") is True:
            refusal = sandbox_refusal(early, args.engine_root)
            if refusal:
                print(json.dumps({"error": refusal}), file=sys.stderr)
                return 2
            os.environ["CLAUDE_HOME"] = str(claude_dir().parent)
            claude_dir().mkdir(parents=True, exist_ok=True)
            Path(os.environ["COORDINATOR_SETTINGS_HOME"]).mkdir(parents=True, exist_ok=True)
            engine_root_arg = args.engine_root or early["engine_root"]
            global _SANDBOX_ENGINE_ROOT
            _SANDBOX_ENGINE_ROOT = str(Path(engine_root_arg).expanduser().resolve())
    if engine_root_arg or args.engine_target:
        if args.plan or args.check_drift:
            ap.error("--engine-root/--engine-target write the registry; not with --plan or --check-drift")
        if args.answers:
            try:
                raw = _load_answers(args.answers)
                skipped_runtime_hosts(raw)
            except (OSError, ValueError) as exc:
                print(json.dumps({"error": f"bad answers: {exc}"}), file=sys.stderr)
                return 2
        try:
            written = register_engine(engine_root_arg, args.engine_target)
        except (OSError, ValueError, ImportError) as exc:
            text = f"engine registration failed: {exc}"
            try:
                engine_failure = _installer_helper("engine_failure")
            except (OSError, ImportError) as why:
                text += f" ({why})"
            else:
                if engine_failure.is_engine_failure(exc):
                    text = engine_failure.message("coordinator_install", exc, effect=engine_failure.EFFECT_NOT_RUN)
            print(json.dumps({"error": text}), file=sys.stderr)
            return 2
        print("registered " + ", ".join(written), file=sys.stderr)
    default_plugin_root_env()

    if args.check_drift:
        problems = check_manifest_drift()
        for p in problems:
            print(f"DRIFT: {p}", file=sys.stderr)
        return 1 if problems else 0

    planning = args.plan or (args.i_am_agent and not args.answers)
    if planning:
        plan = build_plan(args.permission_mode, tuple(dict.fromkeys(["claude", *(args.host or [])])))
        print(json.dumps(plan, indent=2))
        return 0
    _migrate_settings_home_step()
    drift = check_manifest_drift() if manifest_found() and not planning else []
    if drift:
        root, source = plugin_root_source()
        refusal = {"error": "manifest/step drift", "plugin_root": str(root),
                   "plugin_root_source": source, "problems": drift}
        if os.environ.get("CLAUDE_PLUGIN_ROOT") and is_marketplace_cache_root(os.environ["CLAUDE_PLUGIN_ROOT"]):
            pin = cache_root_remedy()
            refusal["remedy"] = (f"CLAUDE_PLUGIN_ROOT names a stale marketplace cache copy; pin it to {pin} "
                                 f"(export CLAUDE_PLUGIN_ROOT={pin}) or unset it" if pin else
                                 "CLAUDE_PLUGIN_ROOT names a stale marketplace cache copy; "
                                 "pin it to the DoE checkout's coordinator/ directory or unset it")
        print(json.dumps(refusal, indent=2), file=sys.stderr)
        return 3
    if args.express and args.custom:
        ap.error("--express and --custom are alternatives")
    if not (args.answers or args.non_interactive or args.express or args.custom) and _stdin_can_answer():
        args.express = True
    if not (args.answers or args.non_interactive or args.express or args.custom):
        ap.error("pass --plan, --express, --custom, --answers <file|json>, --non-interactive, or --i-am-agent")
    if (args.express or args.custom) and not _stdin_can_answer():
        print(json.dumps({"error": "stdin is not a terminal; pass --answers <file|json> or --non-interactive"}),
              file=sys.stderr)
        return 2
    try:
        if args.express or args.custom:
            _INTERACTIVE_WALK = True
            raw = walk_decisions(args.permission_mode, sys.stdin, sys.stdout, custom=args.custom)
            args.format = "text"
        elif raw is None:
            raw = _load_answers(args.answers)
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": f"bad answers: {exc}"}), file=sys.stderr)
        return 2
    only = set(args.only.split(",")) if args.only else None
    answers, problems = resolve_answers(raw, args.permission_mode, args.non_interactive, only)
    if problems:
        print(json.dumps({"error": "invalid answers", "problems": problems}, indent=2), file=sys.stderr)
        return 2
    if "posture" in answers.get("inherited", {}) and not _INTERACTIVE_WALK:
        print(inherited_posture_line(answers["posture"]), file=sys.stderr)
    block = execute(answers, only, args.permission_mode)
    print(render_text(block) if args.format == "text" else json.dumps(block, indent=2))
    if not only and not block["receipt"]["written"]:
        return 1
    return 1 if block["summary"][FAILED] or block["summary"][BLOCKED] else 0


if __name__ == "__main__":
    sys.exit(main())
