"""Shared env shaping for every sandboxed codex spawn site.

Apply `shape_codex_child` to the FINAL child env, after every overlay and just before Popen, so the
preflight judges the env that is actually spawned.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import sys
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from coordinator_core.codex_runner.sandbox_preflight import (
    SandboxSetupRefused,
    check_pwsh_launchable,
    is_windowsapps_path,
)
from coordinator_core.content_root import installed_plugin_root
from coordinator_core.resolve_coordinator_clone import resolve_content_root_spawn_free
from coordinator_core.trusted_root_guard import installed_cache_plugin_root

WRITABLE_TEMP_RELPATH = Path("scratch") / "codex-tmp"
REAL_HOME_MARKER = ".real-codex-home"
WORKER_SKILLS_DIRNAME = "skills"
GENERATIONS_HOME_DIRNAME = "skill-generations"
LAUNCH_HOMES_DIRNAME = "launches"
_SEED_PATH = Path(__file__).resolve().parents[2] / "coordinator" / "bin" / "unimatrix-doctrine-seed.py"
_seed_module = None


class CoreSkillsProjectionRefused(SandboxSetupRefused):
    """Importable for callers that name it; no longer raised out of `shape_codex_child` (see `SkillsProjection`).
    `reason` is the seeder's CoreSkillsRefused.reason, or plugin-root-missing / projection-failed."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"codex worker home core skills refused ({reason}): {detail}")
        self.reason = reason
        self.detail = detail


def _seeder() -> object:
    global _seed_module
    if _seed_module is None:
        spec = importlib.util.spec_from_file_location("unimatrix_doctrine_seed", _SEED_PATH)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _seed_module = mod
    return _seed_module


@dataclass(frozen=True)
class SkillsProjection:
    """Outcome of projecting the pinned core skills into a worker home; never raised.

    `status` is `projected`, `stale` (a self-consistent source that lacks a pinned name or carries another manifest;
    `missing` names the absent skills), `root-split` (an explicit root and the child env root differ; `detail` names
    both) or `unavailable`. `reason` is empty when projected, else a pin reason, the seeder's CoreSkillsRefused.reason or
    plugin-root-missing / projection-failed. `root` and `rung` name the plugin root used, `pin` the published Coordinator
    content pin, `generation` the pinned manifest identity, `launch_id` this launch and `gen_dir` the verified generation
    directory the launch's skills were copied from (empty unless projected). `manifest_hash` is the manifest identity the
    validated root matched (the exported CLAUDE_PLUGIN_ROOT's pin), `candidates` the ladder trail as
    `<rung>|<root>|<verified|stale|unverifiable|error>` and `masked_by_user_skills` maps each skill missing from the
    effective CODEX_HOME to whether `~/.agents/skills/<name>/SKILL.md` exists (a miss stays a miss either way).
    """

    status: str
    reason: str = ""
    detail: str = ""
    root: str = ""
    rung: str = ""
    skills: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    pin: str = ""
    launch_id: str = ""
    generation: str = ""
    gen_dir: str = ""
    manifest_hash: str = ""
    candidates: tuple[str, ...] = ()
    masked_by_user_skills: dict[str, bool] = field(default_factory=dict)


PROJECTED = "projected"
STALE = "stale"
ROOT_SPLIT = "root-split"
UNAVAILABLE = "unavailable"
DRIFT = "drift"
FAILED = "failed"
PROJECTION_STATUSES = (PROJECTED, STALE, DRIFT, ROOT_SPLIT, UNAVAILABLE, FAILED)
PROJECTION_ENV = "COORDINATOR_SKILLS_PROJECTION"
PIN_PATH = Path(__file__).with_name("core_skills_pin.json")


def _load_pin() -> dict:
    """The engine's binding to the published Coordinator content it was built against; `{}` when unreadable."""
    try:
        pin = json.loads(PIN_PATH.read_text(encoding="utf-8"))
        return pin if isinstance(pin, dict) else {}
    except (OSError, ValueError):
        return {}


def _has_core_list(root: str) -> bool:
    return bool(root) and os.path.isfile(os.path.join(root, "skills", "codex-core-skills.txt"))


def _resolve_plugin_root(environ: Mapping[str, str], plugin_root: Path | None = None) -> tuple[str, str]:
    """Return (root, rung) of the first plugin root candidate, or ("", "") when none resolves; unvalidated.

    `environ` is the composed CHILD env: its CLAUDE_PLUGIN_ROOT is the launcher-bound root. No rung reads the process
    os.environ. Candidates come from `_root_candidates`.
    """
    return next(iter(_root_candidates(environ, plugin_root)), ("", ""))


def _norm_root(path: str) -> str:
    return os.path.normcase(os.path.normpath(str(path).strip('"')))


_INSTALLER_PATH = Path(__file__).resolve().parents[2] / "coordinator" / "lib" / "install" / "coordinator_install.py"
_installer_module = None


def _installer() -> object:
    global _installer_module
    if _installer_module is None:
        spec = importlib.util.spec_from_file_location("_codex_spawn_env_installer", _INSTALLER_PATH)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        try:
            spec.loader.exec_module(mod)
        except BaseException:
            sys.modules.pop(spec.name, None)
            raise
        _installer_module = mod
    return _installer_module


def live_plugin_root() -> str:
    """The plugin root the installer treats as live on this box, or "" when the box is not a DoE box.

    A DoE box's live root is the `.coordinator-plugin-root` breadcrumb, else the `coordinator/` dir of the DoE tree the
    machine evidence names; the marketplace cache is never live there. Reads the installer's own resolvers, so the
    projection and `coordinator_install --plan` cannot name different roots. Raises when the installer cannot load."""
    inst = _installer()
    doctrine = inst.doctrine_root()
    if doctrine:
        return str(doctrine)
    tree = inst.doe_tree_from_evidence()
    return str(tree / "coordinator") if tree else ""


def _ladder_candidates(child_env: Mapping[str, str], trail: list[str] | None = None) -> Iterator[tuple[str, str]]:
    """Lazily yield the ladder's (root, rung) candidates: a rung is looked up only when the consumer asks for the next
    one, so a fault in an unreached rung never touches an earlier verified candidate. A faulting rung is skipped and
    noted in `trail`."""

    seen: set[str] = set()

    def lookups() -> Iterator[tuple[str, object]]:
        yield "live_root", lambda: [live_plugin_root()]
        yield "installed_cache", lambda: [installed_cache_plugin_root(dict(child_env))]
        # invariant: installed_plugin_root() reads the process CLAUDE_PLUGIN_ROOT, so it is not a child-env rung while one is set
        yield "installed_plugin", lambda: [] if os.environ.get("CLAUDE_PLUGIN_ROOT") else [installed_plugin_root()]
        yield "content_root", lambda: _nested(resolve_content_root_spawn_free(environ=child_env))

    def _nested(base: object) -> list[str]:
        return [os.path.join(base, "coordinator"), base] if base else []

    for rung, look in lookups():
        try:
            roots = [r for r in look() if _has_core_list(r)]
        except Exception as exc:  # noqa: BLE001 - one rung's fault must not end the ladder
            if trail is not None:
                trail.append(f"{rung}||error:{exc}")
            continue
        for root in roots:
            if _norm_root(root) not in seen:
                seen.add(_norm_root(root))
                yield root, rung


def _root_candidates(child_env: Mapping[str, str], plugin_root: Path | None = None, trail: list[str] | None = None) -> Iterator[tuple[str, str]]:
    """Ordered (root, rung) candidates: the explicit `plugin_root`, the child env CLAUDE_PLUGIN_ROOT, else the lazy ladder
    (the installer's live root on a DoE box, newest installed cache, installed plugin, content root; the content root as
    `<root>/coordinator` then `<root>`, counting only with `<root>/skills/codex-core-skills.txt`), every rung read from `child_env`."""
    explicit = [(str(plugin_root), "plugin_root")] if plugin_root else []
    child_root = next((v for k, v in child_env.items() if k.upper() == "CLAUDE_PLUGIN_ROOT" and v), "")
    if child_root:
        explicit.append((child_root, "CLAUDE_PLUGIN_ROOT"))
    return iter(explicit) if explicit else _ladder_candidates(child_env, trail)


def _git_blob(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _validate_against_pin(root: str, pin: dict) -> tuple[str, tuple[str, ...], str] | None:
    """None when `root` is the pinned content; else (reason, missing names, detail) for a stale source.

    A list file that is absent or unreadable is left to the seeder's own refusal. A root with neither a shipped
    manifest nor a git checkout is `unverifiable` (reason, no missing names). A shipped manifest must be the pinned blob;
    a git checkout with no manifest must hold every pinned file at its pinned blob.
    """
    skills = Path(root) / "skills"
    try:
        listed = _seeder()._core_skill_names(skills)
    except Exception:  # noqa: BLE001 - the seeder reports an unreadable list
        return None
    if listed is None:
        return None
    required = list(pin.get("required") or ())
    missing = tuple(n for n in required if n not in listed)
    if missing:
        return "required-skills-missing", missing, f"{skills / 'codex-core-skills.txt'} lacks {', '.join(missing)}"
    manifest = Path(root) / ".coordinator" / "expected-manifest.json"
    pinned_manifest = str(pin.get("manifest_blob") or "")
    try:
        got = _git_blob(manifest.read_bytes())
    except FileNotFoundError:
        pins = _seeder()._git_checkout_pins(skills) if skills.is_dir() else None
        if pins is None:
            return "unverifiable", (), f"{root} ships no manifest and is no git checkout; its list alone verifies nothing"
        for rel, blob in (pin.get("files") or {}).items():
            if pins.get(rel) != blob:
                return "pin-mismatch", (), f"{rel} is not the pinned blob {blob}"
        return None
    except OSError:
        return None
    if not pinned_manifest or got != pinned_manifest:
        return "manifest-mismatch", (), f"{manifest} blob {got} != pinned manifest {pinned_manifest}"
    return None


def _select_root(
    child_env: Mapping[str, str],
    plugin_root: Path | None,
    pin: dict,
    ident: dict[str, str],
) -> tuple[str, str, tuple[str, ...]] | SkillsProjection:
    """The first candidate root that validates against `pin` as (root, rung, candidate trail), else the SkillsProjection
    to record. Candidates are tried lazily in ladder order; a stale one is remembered and a later one may still verify, a
    list-only one is `unverifiable` and skipped. An explicit or child-env bound root never falls through to the ladder."""
    child_root = next((v for k, v in child_env.items() if k.upper() == "CLAUDE_PLUGIN_ROOT" and v), "")
    if plugin_root and child_root and _norm_root(str(plugin_root)) != _norm_root(child_root):
        return SkillsProjection(
            ROOT_SPLIT,
            "root-split",
            f"explicit plugin root {plugin_root} differs from child env CLAUDE_PLUGIN_ROOT {child_root}",
            str(plugin_root),
            "plugin_root",
            **ident,
        )
    trail: list[str] = []
    bound = bool(plugin_root) or bool(child_root)
    stale: SkillsProjection | None = None
    unverifiable: SkillsProjection | None = None
    for root, rung in _root_candidates(child_env, plugin_root, trail):
        verdict = _validate_against_pin(root, pin)
        if verdict is not None and verdict[0] == "unverifiable" and bound:
            verdict = None
        if verdict is None:
            trail.append(f"{rung}|{root}|verified")
            return root, rung, tuple(trail)
        reason, missing, detail = verdict
        if reason == "unverifiable":
            trail.append(f"{rung}|{root}|unverifiable")
            unverifiable = unverifiable or SkillsProjection(UNAVAILABLE, "unverifiable", detail, root, rung, **ident)
            continue
        trail.append(f"{rung}|{root}|stale")
        stale = stale or SkillsProjection(STALE, reason, detail, root, rung, missing=missing, **ident)
    result = stale or unverifiable
    if result is None:
        return SkillsProjection(
            UNAVAILABLE,
            "plugin-root-missing",
            "no explicit root, child env CLAUDE_PLUGIN_ROOT, installed plugin cache, installed coordinator-claude plugin, or content root",
            candidates=tuple(trail),
            **ident,
        )
    return replace(result, candidates=tuple(trail))


def project_core_skills(
    home: Path,
    environ: Mapping[str, str],
    plugin_root: Path | None = None,
    *,
    child_env: Mapping[str, str] | None = None,
) -> SkillsProjection:
    """Materialise the seeder's pinned core skill generation under `<home>/skill-generations`, from a root validated
    against the pin; the returned `gen_dir` is what `_isolate_codex_home` copies into the launch's `skills/`.

    `child_env` is the composed child env whose CLAUDE_PLUGIN_ROOT and every ladder rung bind the root (default:
    `environ`); the process os.environ is never read for the root. Never raises: a stale or split root, no root, a missing
    list, source or pin, a hash mismatch or any other failure returns a non-projected SkillsProjection.
    """
    ident = {"pin": "", "launch_id": uuid.uuid4().hex, "generation": ""}
    try:
        pin = _load_pin()
        ident.update(pin=str(pin.get("coordinator") or ""), generation=str(pin.get("manifest_blob") or ""))
        chosen = _select_root(child_env if child_env is not None else environ, plugin_root, pin, ident)
    except Exception as exc:  # noqa: BLE001 - a registry or resolver fault must not refuse a launch
        return SkillsProjection(UNAVAILABLE, "plugin-root-missing", f"plugin root resolution failed: {exc}", **ident)
    if isinstance(chosen, SkillsProjection):
        return chosen
    root, rung, trail = chosen
    ident["candidates"] = trail
    ident["manifest_hash"] = ident["generation"]
    try:
        seed = _seeder()
    except Exception as exc:  # noqa: BLE001 - projection must never refuse a launch
        return SkillsProjection(UNAVAILABLE, "projection-failed", f"{_SEED_PATH}: {exc}", root, rung, **ident)
    try:
        selection = seed.verify_core_skill_pins(Path(root) / "skills", None, tuple(pin.get("required") or ()))
        gen = seed.apply_core_selection(home / GENERATIONS_HOME_DIRNAME, selection)
    except seed.CoreSkillsRefused as exc:
        return SkillsProjection(UNAVAILABLE, exc.reason, exc.detail, root, rung, **ident)
    except Exception as exc:  # noqa: BLE001 - projection must never refuse a launch
        return SkillsProjection(UNAVAILABLE, "projection-failed", str(exc), root, rung, **ident)
    return SkillsProjection(PROJECTED, "", "", root, rung, tuple(selection.names), gen_dir=str(gen), **ident)


def projection_receipt(result: SkillsProjection) -> dict[str, object]:
    """The structured receipt field for one launch: {status, reason, missing, root, pin} plus skills, rung and launch identity.

    `status` is one of PROJECTION_STATUSES; a seeder `drift` or `failed` refusal, which `project_core_skills` records as
    unavailable with that reason, is reported under its own status.
    """
    status = result.reason if result.status == UNAVAILABLE and result.reason in (DRIFT, FAILED) else result.status
    return {
        "status": status,
        "reason": result.reason,
        "missing": list(result.missing),
        "root": result.root,
        "pin": result.pin,
        "skills": list(result.skills),
        "rung": result.rung,
        "launch_id": result.launch_id,
        "generation": result.generation,
        "manifest_hash": result.manifest_hash,
        "candidates": list(result.candidates),
        "masked_by_user_skills": dict(result.masked_by_user_skills),
    }


def _user_skills_masking(result: SkillsProjection, launch_home: Path, env: Mapping[str, str], environ: Mapping[str, str]) -> SkillsProjection:
    """Record, for each pinned skill the launch's own CODEX_HOME/skills lacks, whether `~/.agents/skills/<name>/SKILL.md`
    exists; that user-skills copy never turns the miss into a pass. The miss is judged on the effective CODEX_HOME only."""
    if result.status == PROJECTED:
        return result
    missing = tuple(n for n in (_load_pin().get("required") or ()) if not (launch_home / WORKER_SKILLS_DIRNAME / n / "SKILL.md").is_file())
    home = next((src[k] for src in (env, environ) for k in ("HOME", "USERPROFILE") if src.get(k)), "")
    masked = {n: bool(home) and (Path(home) / ".agents" / "skills" / n / "SKILL.md").is_file() for n in missing}
    return replace(result, masked_by_user_skills=masked)


def _record_projection(env: dict[str, str], home: Path, result: SkillsProjection) -> None:
    """Write `<home>/skills-projection.<launch_id>.json`, set COORDINATOR_SKILLS_PROJECTION on `env`, log one stderr line
    when not projected. The record is keyed by launch, never one shared file a later launch overwrites."""
    try:
        (home / f"skills-projection.{result.launch_id or 'unknown'}.json").write_text(json.dumps(asdict(result), indent=2), encoding="utf-8")
    except OSError:
        pass
    label = f"skills-projection-{result.status}"
    env[_key(env, PROJECTION_ENV) or PROJECTION_ENV] = PROJECTED if result.status == PROJECTED else f"{label}:{result.reason}"
    if result.status != PROJECTED:
        print(f"codex worker {label} ({result.reason}): {result.detail}", file=sys.stderr)
    root_key = _key(env, "CLAUDE_PLUGIN_ROOT")
    if result.status == PROJECTED and result.root:
        env[root_key or "CLAUDE_PLUGIN_ROOT"] = result.root
    elif root_key:
        del env[root_key]


def _key(env: Mapping[str, str], name: str) -> str | None:
    return next((k for k in env if k.upper() == name), None)


def _same_dir(a: str, b: str) -> bool:
    return os.path.normcase(os.path.normpath(a.strip('"'))) == os.path.normcase(os.path.normpath(b.strip('"')))


def _holds_pwsh(entry: str) -> bool:
    return bool(entry) and os.path.isfile(os.path.join(entry.strip('"'), "pwsh.exe"))


def place_installed_pwsh(
    env: dict[str, str], environ: Mapping[str, str], *, windows: bool | None = None
) -> dict[str, str]:
    """Put the installed PowerShell 7 dir first among pwsh holders and drop WindowsApps pwsh alias dirs.

    No-op unless Windows and `%ProgramFiles%\\PowerShell\\7\\pwsh.exe` exists. Mutates and returns `env`.
    """
    if windows is None:
        windows = os.name == "nt"
    if not windows:
        return env
    root = next((v for k, v in environ.items() if k.upper() == "PROGRAMFILES" and v), None)
    if not root:
        return env
    pwsh_dir = os.path.join(root, "PowerShell", "7")
    if not os.path.isfile(os.path.join(pwsh_dir, "pwsh.exe")):
        return env
    path_key = _key(env, "PATH")
    entries = env[path_key].split(os.pathsep) if path_key else []
    first = next((i for i, e in enumerate(entries) if _holds_pwsh(e)), None)
    rest = [e for e in entries if not (e and _same_dir(e, pwsh_dir))]
    if first is None:
        shaped = [*rest, pwsh_dir]
    else:
        at = sum(1 for e in entries[:first] if not (e and _same_dir(e, pwsh_dir)))
        shaped = [*rest[:at], pwsh_dir, *rest[at:]]
    shaped = [e for e in shaped if not (is_windowsapps_path(e) and _holds_pwsh(e))]
    joined = os.pathsep.join(shaped)
    if joined != (env[path_key] if path_key else None):
        env[path_key or "PATH"] = joined
    return env


def shape_codex_child(
    env: dict[str, str], *, projection_out: list[SkillsProjection] | None = None, **kwargs: object
) -> dict[str, str]:
    """`shape_codex_child_launch` returning only the shaped env; see it for the arguments and the refusal contract.

    A caller needing this launch's own SkillsProjection passes a list as `projection_out`; it receives that outcome
    (appended once, nothing for a launch without `writable_root`).
    """
    shaped, projection = shape_codex_child_launch(env, **kwargs)
    if projection_out is not None and projection is not None:
        projection_out.append(projection)
    return shaped


def shape_codex_child_launch(
    env: dict[str, str],
    *,
    writable_root: str | os.PathLike[str] | None,
    worker_home_root: Path | None = None,
    environ: Mapping[str, str] | None = None,
    windows: bool | None = None,
    plugin_root: Path | None = None,
) -> tuple[dict[str, str], SkillsProjection | None]:
    """Return (env, this launch's SkillsProjection or None without `writable_root`); raise SandboxSetupRefused if unsafe.

    Mutates and returns `env`. On Windows, inserts the installed PowerShell 7 dir immediately before
    the first PATH entry holding a pwsh.exe (appended when none does), so a leading private-bin stays
    first, and drops every WindowsApps PATH entry holding a pwsh.exe alias once the installed pwsh
    exists. With `writable_root` (an engine-launched worker), TEMP and TMP become the existing
    `<writable_root>/scratch/codex-tmp` and CODEX_HOME becomes a seeded worker home with no AGENTS.md;
    with None both are left as inherited. The worker home also gets the pinned core skills from `plugin_root`
    (see `project_core_skills`); a failed projection never refuses the launch: it is recorded as `skills-projection-unavailable`
    in `<home>/skills-projection.json`, the child env COORDINATOR_SKILLS_PROJECTION and one stderr line. Ends with `check_pwsh_launchable(env)`, whose
    `SandboxSetupRefused` propagates. Stat and mkdir only; no spawn.
    """
    if windows is None:
        windows = os.name == "nt"
    place_installed_pwsh(env, os.environ if environ is None else environ, windows=windows)
    projection = None
    if writable_root is not None:
        tmp = Path(writable_root) / WRITABLE_TEMP_RELPATH
        tmp.mkdir(parents=True, exist_ok=True)
        for name in ("TEMP", "TMP"):
            env[_key(env, name) or name] = str(tmp)
    if writable_root is not None:
        # Every codex SessionStart/Stop hook classifies the child from this env; a root `codex exec`
        # with no marker is read as a human EM and handed EM doctrine. An explicit non-em role wins.
        if env.get("COORDINATOR_AGENT_ROLE") in (None, "", "em"):
            env["COORDINATOR_AGENT_ROLE"] = "worker"
        projection = _isolate_codex_home(env, worker_home_root or Path(writable_root), os.environ if environ is None else environ, worker=True, plugin_root=plugin_root)
    check_pwsh_launchable(env)
    return env, projection


def _real_codex_home(env: Mapping[str, str], environ: Mapping[str, str]) -> Path | None:
    for source in (env, environ):
        k = _key(source, "CODEX_HOME")
        if k and source[k]:
            return Path(source[k])
    # Trap: Path.home() raises with no HOME/USERPROFILE; that must not pre-empt the pwsh preflight refusal.
    try:
        return Path.home() / ".codex"
    except RuntimeError:
        return None


def _home_writable(home: Path) -> bool:
    probe = home / "tmp" / f".probe-{os.getpid()}"
    try:
        probe.parent.mkdir(parents=True, exist_ok=True)
        probe.write_bytes(b"")
        probe.unlink()
    except OSError:
        return False
    return True


_HOOK_STATE_HEADER = re.compile(r"^(\[hooks\.state\.')(.*?)(:[a-z_]+:\d+:\d+'\])", re.MULTILINE)


def rekey_hook_trust(config_text: str, old_hooks: Path, new_hooks: Path) -> str:
    """Re-key `[hooks.state.'<hooks.json>:<event>:i:j']` headers from `old_hooks` to `new_hooks`.

    Codex keys hook trust by the hooks.json absolute path (the trusted_hash covers the hook body), so a
    copied hooks.json is untrusted until its entries carry the copy's path. Other paths are untouched.
    """
    old = os.path.normcase(os.path.normpath(str(old_hooks)))

    def swap(m: re.Match[str]) -> str:
        if os.path.normcase(os.path.normpath(m.group(2))) != old:
            return m.group(0)
        return f"{m.group(1)}{new_hooks}{m.group(3)}"

    return _HOOK_STATE_HEADER.sub(swap, config_text)


def _isolate_codex_home(
    env: dict[str, str],
    writable_root: Path,
    environ: Mapping[str, str],
    *,
    worker: bool = False,
    plugin_root: Path | None = None,
) -> SkillsProjection | None:
    """Point the child's CODEX_HOME at `<writable_root>/scratch/codex-home`, seeded with auth, config, hooks.

    Always when `worker` (an engine-launched stage worker, which must never read the real home's AGENTS.md
    EM doctrine). Otherwise only when the parent is codex-sandboxed (CODEX_SANDBOX /
    CODEX_SANDBOX_NETWORK_DISABLED set) or the real home rejects a write, else the env is untouched.
    Copies only auth.json, hooks.json, models_cache.json and config.toml (hook trust re-keyed to the isolated hooks.json),
    never AGENTS.md, sessions, logs or tmp. A worker home also gets the pinned core skills and a projection record.
    Child env only.
    """
    real = _real_codex_home(env, environ)
    if real is None:
        return
    sandboxed = any(_key(environ, n) for n in ("CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED"))
    if not worker and not sandboxed and _home_writable(real):
        return
    home = writable_root / "scratch" / "codex-home"
    _seed_home(real, home)
    launch_home = home
    projection = None
    if worker:
        projection = project_core_skills(home, environ, plugin_root, child_env=env)
        projection, launch_home = _place_launch_skills(home, real, projection)
        projection = _user_skills_masking(projection, launch_home, env, environ)
        _record_projection(env, launch_home, projection)
    env[_key(env, "CODEX_HOME") or "CODEX_HOME"] = str(launch_home)
    return projection


def _seed_home(real: Path, home: Path) -> None:
    """Create `home` and seed it from the real codex home: auth, config (hook trust re-keyed), hooks, model catalogue."""
    home.mkdir(parents=True, exist_ok=True)
    (home / "AGENTS.md").unlink(missing_ok=True)
    # Trap: hooks.json carries codex's only guard (PreToolUse host-guard). Without it, or with its trust
    # entries still keyed to the real path, the isolated child runs every tool unguarded and silently.
    for name in ("auth.json", "config.toml", "hooks.json", "models_cache.json"):
        src, dst = real / name, home / name
        try:
            if src.is_file() and (not dst.is_file() or src.stat().st_mtime > dst.stat().st_mtime):
                part = home / f"{name}.{os.getpid()}.{uuid.uuid4().hex}.part"
                try:
                    if name == "config.toml":
                        part.write_text(
                            rekey_hook_trust(src.read_text(encoding="utf-8"), real / "hooks.json", home / "hooks.json"),
                            encoding="utf-8",
                            newline="",
                        )
                        shutil.copystat(src, part)
                    else:
                        shutil.copy2(src, part)
                    os.replace(part, dst)
                finally:
                    part.unlink(missing_ok=True)
        except (OSError, UnicodeError):
            continue
    # Trap: a home seeded before re-keying existed keeps a config copy no older than the real one, so the
    # copy step skips it and its trust stays on the real path; re-key the existing copy in place too.
    cfg = home / "config.toml"
    try:
        text = cfg.read_text(encoding="utf-8")
        rekeyed = rekey_hook_trust(text, real / "hooks.json", home / "hooks.json")
        if rekeyed != text:
            cfg.write_text(rekeyed, encoding="utf-8", newline="")
    except (OSError, UnicodeError):
        pass
    try:
        (home / REAL_HOME_MARKER).write_text(str(real), encoding="utf-8")
    except OSError:
        pass


def _visible_entries(skills: Path) -> list[str]:
    try:
        return [e for e in os.listdir(skills) if not e.startswith(".")]
    except OSError:
        return []


def _private_home(base: Path, real: Path, launch_id: str) -> Path:
    """`<base>/launches/<launch_id>`: a home of this launch alone, seeded like `base` and holding no skills."""
    home = base / LAUNCH_HOMES_DIRNAME / (launch_id or uuid.uuid4().hex)
    _seed_home(real, home)
    shutil.rmtree(home / WORKER_SKILLS_DIRNAME, ignore_errors=True)
    return home


def _copy_generation(gen: Path, skills: Path, names: tuple[str, ...]) -> None:
    for name in names:
        shutil.copytree(gen / name, skills / name, symlinks=False)


def _expose_shared(skills: Path, gen: Path, names: tuple[str, ...], seed: object) -> bool:
    """Make `<skills>/<name>` a real copy of `<gen>/<name>` for every name, all or none; False when it cannot be done.

    Under the refresh lock. An entry that already holds exactly the generation's bytes is left untouched (a running worker
    may read it); one holding other content is never rewritten, so the caller falls back to a home of its own.
    """
    import time

    want = {name: seed._tree_hashes(gen / name) for name in names}
    if not names or not all(want.values()):
        return False
    deadline = time.monotonic() + 5.0
    while True:
        try:
            with seed._skill_refresh_lock(skills):
                skills.mkdir(parents=True, exist_ok=True)
                missing = []
                for name in names:
                    if os.path.lexists(skills / name):
                        if seed._tree_hashes(skills / name) != want[name]:
                            return False
                    else:
                        missing.append(name)
                placed: list[Path] = []
                try:
                    for name in missing:
                        stage = skills / f".stage-{uuid.uuid4().hex}-{name}"
                        try:
                            shutil.copytree(gen / name, stage, symlinks=False)
                            os.replace(stage, skills / name)
                        finally:
                            shutil.rmtree(stage, ignore_errors=True)
                        placed.append(skills / name)
                except OSError:
                    for entry in placed:
                        shutil.rmtree(entry, ignore_errors=True)
                    return False
                return True
        except OSError as exc:
            if "refresh in progress" not in str(exc) or time.monotonic() >= deadline:
                return False
            time.sleep(0.02)


def _place_launch_skills(base: Path, real: Path, projection: SkillsProjection) -> tuple[SkillsProjection, Path]:
    """Give this launch a coherent `skills/` and return (projection to record, CODEX_HOME for the launch).

    A projected generation is exposed as real copies in `base` when they match or are absent, else in a private home of this
    launch; never a link into a shared or source root and never a rewrite of another launch's view. A launch that is not
    projected gets `base` only while `base/skills` holds nothing, else a private home with no skills.
    """
    if projection.status == PROJECTED and projection.gen_dir:
        try:
            gen, names = Path(projection.gen_dir), tuple(projection.skills)
            if _expose_shared(base / WORKER_SKILLS_DIRNAME, gen, names, _seeder()):
                return projection, base
            home = _private_home(base, real, projection.launch_id)
            (home / WORKER_SKILLS_DIRNAME).mkdir(parents=True, exist_ok=True)
            _copy_generation(gen, home / WORKER_SKILLS_DIRNAME, names)
            return projection, home
        except Exception as exc:  # noqa: BLE001 - a failed exposure degrades the launch, never refuses it
            projection = replace(projection, status=UNAVAILABLE, reason="projection-failed", detail=f"worker skills exposure failed: {exc}", skills=(), gen_dir="")
    if not _visible_entries(base / WORKER_SKILLS_DIRNAME):
        return projection, base
    return projection, _private_home(base, real, projection.launch_id)


def writeback_codex_auth(env: Mapping[str, str], environ: Mapping[str, str] | None = None) -> bool:
    """Propagate a rotated auth.json from the child's isolated CODEX_HOME back to the real codex home.

    Call once after a child launched through `shape_codex_child(writable_root=...)` exits, passing the
    child env. Codex refresh tokens are single-use, so every home must share one token lineage. Copies
    only auth.json, and only when the isolated copy has a newer mtime and different bytes; the write is
    same-directory temp + os.replace with the mtime preserved, so a concurrent reader or writer never
    sees a partial file. The real home is the path `_isolate_codex_home` recorded in the isolated home.
    Returns True when the real home was updated; a missing home, no marker-or-default real home, or any
    OSError is a silent False.
    """
    environ = os.environ if environ is None else environ
    k = _key(env, "CODEX_HOME")
    if not k or not env[k]:
        return False
    home = Path(env[k])
    try:
        recorded = (home / REAL_HOME_MARKER).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return False
    real = Path(recorded) if recorded else _real_codex_home({}, environ)
    if real is None:
        return False
    src, dst = home / "auth.json", real / "auth.json"
    try:
        if os.path.normcase(os.path.abspath(home)) == os.path.normcase(os.path.abspath(real)):
            return False
        if not src.is_file():
            return False
        if dst.is_file() and (src.stat().st_mtime <= dst.stat().st_mtime or src.read_bytes() == dst.read_bytes()):
            return False
        real.mkdir(parents=True, exist_ok=True)
        part = real / f"auth.json.{os.getpid()}.{uuid.uuid4().hex}.part"
        try:
            shutil.copy2(src, part)
            os.replace(part, dst)
        finally:
            part.unlink(missing_ok=True)
    except OSError:
        return False
    return True
