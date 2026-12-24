"""agy writer: one example-retrieval-repo mcpServers entry in mcp_config.json.

apply() reads and writes one config file: the JSON-merged example-retrieval-repo entry in
HostPlan.config_path. It never writes agy's hooks.json (wiring is DoE's). Other servers and top-level keys are preserved
(values and order; whitespace is re-serialised). An existing example-retrieval-repo entry is never overwritten:
equal to ours, or project-rag's own `project-rag-mcp` stdio launcher, it is current, otherwise
drift. The one exception is an entry holding only our address under `url`, a key agy does not read: it moves to `serverUrl`. A config that is unreadable or not a JSON object, or
whose mcpServers is not an object, is reported malformed and left byte-identical.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from coordinator_core.install.write_surface import StaticClause, WriteSurfaceDeclaration, WriteSurfaceEntry
from coordinator_core.install.host_targets import HOST_AGY, MCP_SERVER_NAME, HostPlan, plan
from coordinator_core.install.timeouts import HOST_PLUGIN_CLI_SECS

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = "8767"

#: mcp status values.
MCP_WRITTEN = "written"
MCP_CURRENT = "current"
MCP_WOULD_WRITE = "would-write"
MCP_DRIFT = "drift"
MCP_REPAIRED = "repaired"
MCP_WOULD_REPAIR = "would-repair"
MCP_MALFORMED = "malformed"


@dataclass(frozen=True)
class AgyApply:
    """Outcome of one apply(): the MCP status plus human-readable notes."""

    mcp: str
    config_path: Path
    notes: tuple[str, ...] = field(default_factory=tuple)


def expected_url(env: Mapping[str, str]) -> str:
    """The example-retrieval-repo Streamable HTTP address: PROJECT_RAG_HTTP_HOST/PORT over the 127.0.0.1:8767 default."""
    host = env.get("PROJECT_RAG_HTTP_HOST") or DEFAULT_HOST
    port = env.get("PROJECT_RAG_HTTP_PORT") or DEFAULT_PORT
    return f"http://{host}:{port}/mcp"


def render_entry(url: str) -> dict[str, Any]:
    """The example-retrieval-repo mcpServers value; agy remote servers use `serverUrl` (httpUrl and SSE are unsupported)."""
    return {"serverUrl": url}


class HostInstallRefused(RuntimeError):
    """A real host-config write refused by COORDINATOR_DISABLE_MACHINE_MUTATION."""


def _atomic_write(path: Path, data: str) -> None:
    # Trap: these are the operator's own host configs, outside the install territory, so the
    # machine-mutation switch must reach them; temp paths are allowed (tests root home in tmp_path).
    from coordinator_core.install import substrate as _substrate_mod

    blocked = _substrate_mod._refuse_machine_mutation(str(path), what="agy host config write", check_temp_path=False)
    if blocked:
        raise HostInstallRefused(blocked)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    try:
        tmp.write_bytes(data.encode("utf-8"))
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _is_rag_stdio_launcher(entry: Any) -> bool:
    """True for project-rag's own stdio reconnect-shim entry: a `command` naming `project-rag-mcp` (`.cmd` on win32), no `serverUrl`."""
    if not isinstance(entry, dict) or "serverUrl" in entry:
        return False
    command = entry.get("command")
    if not isinstance(command, str):
        return False
    name = command.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return name in ("project-rag-mcp", "project-rag-mcp.cmd")


def _apply_mcp(hp: HostPlan, url: str, check: bool, notes: list[str]) -> str:
    path = hp.config_path
    doc: dict[str, Any] = {}
    if path.exists():
        try:
            raw = path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            notes.append(f"{path}: unreadable ({exc}); left untouched")
            return MCP_MALFORMED
        if raw.strip():
            try:
                loaded = json.loads(raw)
            except json.JSONDecodeError as exc:
                notes.append(f"{path}: not valid JSON ({exc}); left untouched")
                return MCP_MALFORMED
            if not isinstance(loaded, dict):
                notes.append(f"{path}: top level is not a JSON object; left untouched")
                return MCP_MALFORMED
            doc = loaded
    servers = doc.get("mcpServers", {})
    if not isinstance(servers, dict):
        notes.append(f"{path}: mcpServers is not a JSON object; left untouched")
        return MCP_MALFORMED
    wanted = render_entry(url)
    existing = servers.get(MCP_SERVER_NAME)
    if existing is not None:
        got = existing.get("serverUrl") if isinstance(existing, dict) else None
        if got == url or _is_rag_stdio_launcher(existing):
            return MCP_CURRENT
        if existing == {"url": url}:
            if check:
                return MCP_WOULD_REPAIR
            servers[MCP_SERVER_NAME] = wanted
            _atomic_write(path, json.dumps(doc, indent=2) + "\n")
            notes.append(f"{path}: {MCP_SERVER_NAME} address moved from `url` to `serverUrl`")
            return MCP_REPAIRED
        notes.append(
            f"{path}: existing {MCP_SERVER_NAME} entry differs from {url} "
            f"(found {got if got else 'a non-serverUrl transport'}); not overwritten"
        )
        return MCP_DRIFT
    if check:
        return MCP_WOULD_WRITE
    servers[MCP_SERVER_NAME] = wanted
    doc["mcpServers"] = servers
    _atomic_write(path, json.dumps(doc, indent=2) + "\n")
    return MCP_WRITTEN


def apply(
    home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    check: bool = False,
    platform: Optional[str] = None,
) -> AgyApply:
    """Install the agy example-retrieval-repo entry; check=True writes nothing."""
    env = os.environ if env is None else env
    hp = plan(HOST_AGY, home, env, platform)
    notes: list[str] = []
    mcp = _apply_mcp(hp, expected_url(env), check, notes)
    return AgyApply(mcp, hp.config_path, tuple(notes))


PLUGIN_NAME = "coordinator"
PLUGIN_TREE_DIR = "agy-plugin"
PLUGIN_TIMEOUT_S = HOST_PLUGIN_CLI_SECS

PLUGIN_REGISTERED = "registered"
PLUGIN_UPDATED = "updated"
PLUGIN_CURRENT = "current"
PLUGIN_WOULD_REGISTER = "would-register"
PLUGIN_DEFERRED = "deferred"
PLUGIN_FAILED = "failed"


@dataclass(frozen=True)
class PluginRegistration:
    """Outcome of one register_plugin(): status, the native row it was verified against, and notes."""

    status: str
    tree: Path
    notes: tuple[str, ...] = field(default_factory=tuple)

    @property
    def ok(self) -> bool:
        """False only for a registration that is not effective; a deferred (CLI absent) tree is staged, not failed."""
        return self.status != PLUGIN_FAILED


def staged_tree() -> Path:
    """The generated agy plugin tree the enrol step stages: <settings home>/unimatrix/agy-plugin."""
    from coordinator_core._settings_home import settings_home

    return settings_home() / "unimatrix" / PLUGIN_TREE_DIR


def _run_agy(argv: list[str], env: Mapping[str, str]) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        argv, capture_output=True, text=True, encoding="utf-8", errors="replace", env=dict(env),
        timeout=PLUGIN_TIMEOUT_S, stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _tail(proc: "subprocess.CompletedProcess[str]") -> str:
    text = ((proc.stdout or "") + (proc.stderr or "")).strip().splitlines()
    return text[-1][:200] if text else f"exit {proc.returncode}"


def _staged_skills(tree: Path) -> list[str]:
    root = tree / "skills"
    if not root.is_dir():
        return []
    return sorted(c.name for c in root.iterdir() if (c / "SKILL.md").is_file())


def _tree_version(tree: Path) -> Optional[str]:
    try:
        loaded = json.loads((tree / "plugin.json").read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    version = loaded.get("version") if isinstance(loaded, dict) else None
    return version if isinstance(version, str) else None


def _assess(rows: list[dict], tree: Path) -> list[str]:
    """Why the native inventory is not this tree's effective registration; empty when it is."""
    if not rows:
        return ["not registered natively"]
    if len(rows) > 1:
        return [f"{len(rows)} native {PLUGIN_NAME} registrations"]
    row = rows[0]
    problems: list[str] = []
    if row.get("enabled") is not True:
        problems.append("disabled")
    version = _tree_version(tree)
    if version is not None and row.get("version") != version:
        problems.append(f"version {row.get('version')} != staged {version}")
    wanted = _staged_skills(tree)
    got = row.get("skills")
    if not isinstance(got, list) or sorted(set(got)) != wanted:
        problems.append("native skill inventory differs from the staged tree")
        return problems
    installed = row.get("path")
    if not isinstance(installed, str) or not installed:
        return [*problems, "native row carries no install path"]
    for skill in wanted:
        try:
            same = (Path(installed) / "skills" / skill / "SKILL.md").read_bytes() == (tree / "skills" / skill / "SKILL.md").read_bytes()
        except OSError:
            same = False
        if not same:
            problems.append(f"loaded skill {skill} differs from the staged bytes")
            break
    for sub in ("hooks", "agents", "rules"):
        base = tree / sub
        if not base.is_dir():
            continue
        differing = _first_differing(tree, installed, sorted(p for p in base.rglob("*") if p.is_file()))
        if differing is not None:
            problems.append(f"loaded {differing} differs from the staged bytes")
            break
    return problems


def _first_differing(tree: Path, installed: str, files: list[Path]) -> Optional[str]:
    """Tree-relative posix path of the first staged file whose installed copy is absent or differs; None when all match."""
    for staged in files:
        rel = staged.relative_to(tree)
        try:
            same = (Path(installed) / rel).read_bytes() == staged.read_bytes()
        except OSError:
            same = False
        if not same:
            return rel.as_posix()
    return None


def _native_rows(binary: str, env: Mapping[str, str], runner: Callable[..., Any]) -> tuple[list[dict], Optional[str]]:
    try:
        proc = runner([binary, "plugin", "list", "--json"], env)
    except (OSError, subprocess.SubprocessError) as exc:
        return [], f"agy plugin list failed: {exc}"
    if proc.returncode != 0:
        return [], f"agy plugin list exited {proc.returncode}: {_tail(proc)}"
    try:
        rows = json.loads(proc.stdout or "[]")
    except ValueError as exc:
        return [], f"agy plugin list is not JSON: {exc}"
    if not isinstance(rows, list):
        return [], "agy plugin list is not a JSON array"
    return [r for r in rows if isinstance(r, dict) and r.get("name") == PLUGIN_NAME], None


def _drop_legacy_entry(config_dir: Path, tree: Path, notes: list[str]) -> None:
    """Remove only our plugins.json `entries` registration once the native one is verified; other entries and keys stay."""
    path = config_dir / "plugins.json"
    try:
        data = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return

    def ours(entry: Any) -> bool:
        return (isinstance(entry, dict) and entry.get("include_only") == [tree.name]
                and os.path.normcase(os.path.normpath(str(entry.get("path", "")))) == os.path.normcase(os.path.normpath(str(tree.parent))))

    kept = [e for e in entries if not ours(e)]
    if len(kept) != len(entries):
        data["entries"] = kept
        _atomic_write(path, json.dumps(data, indent=2) + "\n")
        notes.append(f"{path}: dropped the legacy path entry for {tree}")


def register_plugin(
    tree: Optional[Path] = None,
    home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    check: bool = False,
    platform: Optional[str] = None,
    runner: Optional[Callable[..., Any]] = None,
) -> PluginRegistration:
    """Register the staged agy plugin tree through agy's native `plugin install` and verify the native inventory.

    Effective means exactly one enabled `coordinator` row whose version, skill names and loaded
    SKILL.md bytes equal the staged tree. A missing CLI is deferred, any other unmet check is failed;
    check=True installs nothing. Callers pass argv, never a shell string, so paths with spaces hold.
    """
    env = os.environ if env is None else env
    runner = runner or _run_agy
    hp = plan(HOST_AGY, home, env, platform)
    tree = Path(tree) if tree is not None else staged_tree()
    if not (tree / "plugin.json").is_file():
        return PluginRegistration(PLUGIN_FAILED, tree, (f"{tree}: no staged plugin.json; generate the agy plugin tree first",))
    if not hp.binary:
        return PluginRegistration(PLUGIN_DEFERRED, tree, ("agy CLI absent; the staged tree registers on the next setup after agy is installed",))
    child_env = dict(env)
    if home is not None:
        child_env["USERPROFILE" if (platform or sys.platform).startswith("win") else "HOME"] = str(home)
    rows, err = _native_rows(hp.binary, child_env, runner)
    if err:
        return PluginRegistration(PLUGIN_FAILED, tree, (err,))
    if not _assess(rows, tree):
        return PluginRegistration(PLUGIN_CURRENT, tree)
    if check:
        return PluginRegistration(PLUGIN_WOULD_REGISTER, tree, tuple(_assess(rows, tree)))
    config_dir = hp.config_path.parent
    from coordinator_core.install import substrate as _substrate_mod

    blocked = _substrate_mod._refuse_machine_mutation(str(config_dir), what="agy native plugin registration", check_temp_path=False)
    if blocked:
        raise HostInstallRefused(blocked)
    had = bool(rows)
    steps: list[list[str]] = []
    if len(rows) > 1:
        steps.append([hp.binary, "plugin", "uninstall", PLUGIN_NAME])
    steps.append([hp.binary, "plugin", "install", str(tree)])
    for argv in steps:
        try:
            proc = runner(argv, child_env)
        except (OSError, subprocess.SubprocessError) as exc:
            return PluginRegistration(PLUGIN_FAILED, tree, (f"agy plugin {argv[2]} failed: {exc}",))
        if proc.returncode != 0:
            return PluginRegistration(PLUGIN_FAILED, tree, (f"agy plugin {argv[2]} exited {proc.returncode}: {_tail(proc)}",))
    rows, err = _native_rows(hp.binary, child_env, runner)
    if not err and len(rows) == 1 and rows[0].get("enabled") is not True:
        try:
            proc = runner([hp.binary, "plugin", "enable", PLUGIN_NAME], child_env)
        except (OSError, subprocess.SubprocessError) as exc:
            return PluginRegistration(PLUGIN_FAILED, tree, (f"agy plugin enable failed: {exc}",))
        if proc.returncode != 0:
            return PluginRegistration(PLUGIN_FAILED, tree, (f"agy plugin enable exited {proc.returncode}: {_tail(proc)}",))
        rows, err = _native_rows(hp.binary, child_env, runner)
    if err:
        return PluginRegistration(PLUGIN_FAILED, tree, (err,))
    problems = _assess(rows, tree)
    if problems:
        return PluginRegistration(PLUGIN_FAILED, tree, tuple(f"native registration not effective: {p}" for p in problems))
    notes: list[str] = []
    _drop_legacy_entry(config_dir, tree, notes)
    return PluginRegistration(PLUGIN_UPDATED if had else PLUGIN_REGISTERED, tree, tuple(notes))


WRITE_SURFACE = WriteSurfaceDeclaration(
    writer_id="host-install-agy",
    source_module="coordinator_core.install.host_install_agy",
    clauses=(
        StaticClause(
            entries=(
                WriteSurfaceEntry(kind="file-path", path="<home>/.gemini/config/mcp_config.json", reason="_apply_mcp: merges the managed example-retrieval-repo mcpServers entry into the agy MCP config"),
                WriteSurfaceEntry(kind="file-path", path="<home>/.gemini/config/plugins/coordinator", reason="register_plugin: agy's own `plugin install` copies the staged tree here"),
                WriteSurfaceEntry(kind="file-path", path="<home>/.gemini/config/plugins.json", reason="register_plugin: drops only our legacy path entry once the native registration is verified"),
            ),
        ),
    ),
)
