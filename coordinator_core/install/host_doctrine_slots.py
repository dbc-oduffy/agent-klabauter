"""Global doctrine in each host's own slot, from one live copy under the settings home.

The live copy is `<settings home>/global-doctrine/` (AGENTS.md, rules/rules.md, and doctrine.md, the
rendered managed block); the source holds AGENTS.md, or the legacy CLAUDE.md when it has no AGENTS.md,
and a stale live CLAUDE.md is removed once AGENTS.md is written. Codex, agy, Mistral (Vibe) and Muse
take the managed block merged into their global instruction file, every byte outside the markers kept; Grok takes a symlink to doctrine.md (a
copy where the symlink is refused). The block writers are the ones in unimatrix-doctrine-seed.py,
loaded by path.
"""
from __future__ import annotations

import importlib.util
import os
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Iterable, Mapping, Optional

from coordinator_core.install import host_registry
from coordinator_core.install.write_surface import StaticClause, WriteSurfaceDeclaration, WriteSurfaceEntry

HOSTS: tuple[str, ...] = ("codex", "agy", "mistral", "muse", "grok")
LIVE_DIRNAME = "global-doctrine"
DOCTRINE_FILE = "doctrine.md"
GROK_SLOT_NAME = "coordinator-global-doctrine.md"
_SEED_PATH = Path(__file__).resolve().parents[2] / "coordinator" / "bin" / "unimatrix-doctrine-seed.py"
_OFF_VALUES = ("false", "0", "no", "off")
SOURCE_NAMES: tuple[str, ...] = ("AGENTS.md", "CLAUDE.md")
_seed_module = None


class DoctrineSourceError(ValueError):
    """The doctrine source is missing or empty; the live copy stays as it was."""


@dataclass(frozen=True)
class SlotResult:
    """One host's outcome. status: created, added, updated, present, removed, absent, covered, user-file,
    half-marker, refused, error, no-live-copy, or `would-<status>` under check. mode: copy, link, covered."""

    host: str
    status: str
    path: Optional[Path]
    mode: str
    note: str = ""


def _seed() -> "ModuleType":
    global _seed_module
    if _seed_module is None:
        spec = importlib.util.spec_from_file_location("unimatrix_doctrine_seed", _SEED_PATH)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _seed_module = mod
    return _seed_module


def live_dir(settings_home) -> Path:
    """The live copy directory under the settings home."""
    return Path(settings_home) / LIVE_DIRNAME


def doctrine_source_file(directory) -> Optional[Path]:
    """The first of SOURCE_NAMES (AGENTS.md, then legacy CLAUDE.md) that is a file in `directory`, else None."""
    base = Path(directory)
    return next((base / name for name in SOURCE_NAMES if (base / name).is_file()), None)


def resolve_source(coord_root) -> Optional[Path]:
    """The directory holding AGENTS.md (or legacy CLAUDE.md) and rules/: the DoE authoring tree beside a
    dev-repo marker, then templates/global-doctrine, then global-doctrine; None when none holds either name."""
    root = Path(coord_root)
    candidates = []
    if (root.parent / ".coordinator-dev-repo").exists():
        candidates.append(root.parent / LIVE_DIRNAME)
    candidates += [root / "templates" / LIVE_DIRNAME, root / LIVE_DIRNAME]
    return next((c for c in candidates if doctrine_source_file(c) is not None), None)


def _refused(path, what: str) -> Optional[str]:
    from coordinator_core.install import substrate

    return substrate._refuse_machine_mutation(str(path), what=what, check_temp_path=False)


def _within(path, root) -> bool:
    real, base = os.path.normcase(os.path.realpath(path)), os.path.normcase(os.path.realpath(root))
    return real == base or real.startswith(base.rstrip("/\\") + os.sep)


def _read_or_none(path: Path) -> Optional[bytes]:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def refresh_live_copy(source, settings_home, check: bool = False) -> list:
    """Replace AGENTS.md, rules/rules.md and doctrine.md under the live dir from `source` (its AGENTS.md, else
    legacy CLAUDE.md), one atomic replace per file; returns (name, present|written|would-write) pairs, plus
    ("CLAUDE.md", removed|would-remove) when a stale live CLAUDE.md is unlinked after AGENTS.md is in place.
    A missing or empty source raises DoctrineSourceError and leaves the live copy as it was."""
    src = Path(source)
    texts = []
    for path_in in (doctrine_source_file(src) or src / SOURCE_NAMES[0], src / "rules" / "rules.md"):
        try:
            raw = path_in.read_bytes()
        except OSError as exc:
            raise DoctrineSourceError(f"doctrine source unreadable: {path_in}: {exc}") from exc
        if not raw.strip():
            raise DoctrineSourceError(f"doctrine source is empty: {path_in}")
        try:
            texts.append(raw.decode("utf-8"))
        except UnicodeDecodeError as exc:
            raise DoctrineSourceError(f"doctrine source is not UTF-8: {path_in}: {exc}") from exc
    seed = _seed()
    wanted = {
        "AGENTS.md": texts[0],
        "rules/rules.md": texts[1],
        DOCTRINE_FILE: seed.render_doctrine_block(texts[0], texts[1], sys.maxsize),
    }
    live = live_dir(settings_home)
    results = []
    for name, text in wanted.items():
        path = live / name
        if _read_or_none(path) == text.encode("utf-8"):
            results.append((name, "present"))
            continue
        if not check:
            blocked = _refused(path, "global doctrine live copy write")
            if blocked:
                raise OSError(blocked)
            seed._write_rules(path, text)
        results.append((name, "would-write" if check else "written"))
    stale = live / "CLAUDE.md"
    if os.path.lexists(stale):
        if not check:
            blocked = _refused(stale, "global doctrine live copy stale CLAUDE.md removal")
            if blocked:
                raise OSError(blocked)
            stale.unlink()
        results.append(("CLAUDE.md", "would-remove" if check else "removed"))
    return results


def _host_dir(host: str, home, env: Optional[Mapping[str, str]]) -> Path:
    spec = host_registry.spec(host)
    env = os.environ if env is None else env
    if home is not None and not (spec.home_env and env.get(spec.home_env)):
        return Path(home) / spec.home_default
    return host_registry.home(spec, env)


def slot_path(host: str, home=None, env: Optional[Mapping[str, str]] = None) -> Path:
    """The host's global doctrine slot; Codex prefers a nonblank AGENTS.override.md."""
    base = _host_dir(host, home, env)
    if host == "codex":
        override = base / "AGENTS.override.md"
        try:
            if override.is_file() and override.read_text(encoding="utf-8", errors="replace").strip():
                return override
        except OSError:
            pass
        return base / "AGENTS.md"
    if host == "agy":
        return base / "GEMINI.md"
    if host == "grok":
        return base / "rules" / GROK_SLOT_NAME
    return base / "AGENTS.md"


def _grok_scan_on(grok_dir: Path, env: Optional[Mapping[str, str]]) -> bool:
    env = os.environ if env is None else env
    for var in ("GROK_CLAUDE_AGENTS_ENABLED", "GROK_CLAUDE_RULES_ENABLED"):
        if env.get(var, "").strip().lower() in _OFF_VALUES:
            return False
    config = grok_dir / "config.toml"
    try:
        data = tomllib.loads(config.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return True
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return False
    claude = (data.get("compat") or {}).get("claude") if isinstance(data.get("compat"), dict) else None
    return not (isinstance(claude, dict) and (claude.get("agents") is False or claude.get("rules") is False))


def _claude_covers(claude_dir: Path, claude_raw: bytes, rules_raw: bytes) -> bool:
    """True when ~/.claude/CLAUDE.md carries the live doctrine bytes and rules/rules.md the live rules."""
    return (_read_or_none(claude_dir / "CLAUDE.md") == claude_raw
            and _read_or_none(claude_dir / "rules" / "rules.md") == rules_raw)


def _grok_state(path: Path, doctrine: Path) -> tuple:
    """(state, bytes): state is absent, link (ours), file (starts with our marker), half, or user."""
    seed = _seed()
    if os.path.islink(path):
        return ("link" if os.path.realpath(path) == os.path.realpath(doctrine) else "user"), None
    if not os.path.lexists(path):
        return "absent", None
    try:
        raw = path.read_bytes()
    except OSError:
        return "user", None
    text = raw.decode("utf-8", errors="surrogateescape")
    if not text.startswith(seed.DOCTRINE_BEGIN):
        return "user", raw
    return ("file" if seed.DOCTRINE_END in text else "half"), raw


def _link_into_place(path: Path, target: Path) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.lnk")
    try:
        os.symlink(target, tmp)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _would(status: str, check: bool) -> str:
    return f"would-{status}" if check and status != "present" else status


def _grok_apply(path: Path, live: Path, covered: bool, check: bool) -> SlotResult:
    doctrine = live / DOCTRINE_FILE
    if _within(path.parent, live):
        return SlotResult("grok", "refused", path, "link", "slot directory resolves into the live copy")
    state, raw = _grok_state(path, doctrine)
    if state == "user":
        return SlotResult("grok", "covered" if covered else "user-file", path, "covered" if covered else "link",
                          "not our file; left untouched")
    if state == "half":
        return SlotResult("grok", "half-marker", path, "copy", "begin marker without end marker; left untouched")
    if covered:
        if state == "absent":
            return SlotResult("grok", "covered", path, "covered", "Grok reads the Claude doctrine")
        if not check:
            blocked = _refused(path, "grok doctrine slot removal")
            if blocked:
                return SlotResult("grok", "refused", path, "covered", blocked)
            path.unlink()
        return SlotResult("grok", _would("removed", check), path, "covered", "Grok reads the Claude doctrine")
    want = _read_or_none(doctrine)
    if want is None:
        return SlotResult("grok", "no-live-copy", path, "link", f"{doctrine} is absent")
    if state == "link":
        return SlotResult("grok", "present", path, "link")
    if state == "file" and raw == want:
        return SlotResult("grok", "present", path, "copy")
    status = "created" if state == "absent" else "updated"
    if check:
        return SlotResult("grok", _would(status, True), path, "link")
    blocked = _refused(path, "grok doctrine slot write")
    if blocked:
        return SlotResult("grok", "refused", path, "link", blocked)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if state == "file" and _read_or_none(path) != raw:
            raise OSError(f"{path} changed while it was being rewritten; left as found")
        _link_into_place(path, doctrine)
        return SlotResult("grok", status, path, "link")
    except OSError as link_exc:
        if os.path.islink(path) or _read_or_none(path) != raw:
            return SlotResult("grok", "error", path, "link", str(link_exc))
    try:
        _seed()._write_rules(path, want.decode("utf-8", errors="surrogateescape"), raw)
    except OSError as exc:
        return SlotResult("grok", "error", path, "copy", str(exc))
    return SlotResult("grok", status, path, "copy", "symlink refused; copied")


def _copy_apply(host: str, path: Path, claude_text: str, rules_text: str, live: Path, check: bool) -> SlotResult:
    seed = _seed()
    cap = {"codex": seed.CODEX_CAP_BYTES, "agy": seed.AGY_CAP_BYTES}.get(host)
    if _within(path, live):
        return SlotResult(host, "refused", path, "copy", "slot resolves into the live copy")
    try:
        block = seed.render_doctrine_block(claude_text, rules_text, cap if cap is not None else sys.maxsize)
    except ValueError as exc:
        return SlotResult(host, "error", path, "copy", str(exc))
    note = "" if cap is not None else f"{len(block.encode('utf-8'))} bytes; host cap unknown"
    if not check:
        blocked = _refused(path, f"{host} doctrine slot write")
        if blocked:
            return SlotResult(host, "refused", path, "copy", blocked)
    try:
        status = seed.seed_block(path, block, seed.DOCTRINE_BEGIN, seed.DOCTRINE_END, check=check)
    except ValueError as exc:
        return SlotResult(host, "half-marker", path, "copy", f"{exc}; left untouched")
    except OSError as exc:
        return SlotResult(host, "error", path, "copy", str(exc))
    return SlotResult(host, _would(status, check), path, "copy", note)


def apply_slots(hosts: Iterable[str], settings_home, home=None, env: Optional[Mapping[str, str]] = None,
                check: bool = False, paths: Optional[Mapping[str, Path]] = None) -> list:
    """Bring each host's slot to the live copy; one SlotResult per host, a failed host never stopping the rest.
    `paths` overrides a host's slot path. check=True writes nothing."""
    hosts = list(hosts)
    live = live_dir(settings_home)
    doctrine_file = doctrine_source_file(live)
    claude_raw = _read_or_none(doctrine_file) if doctrine_file else None
    rules_raw = _read_or_none(live / "rules" / "rules.md")
    results = []
    for host in hosts:
        if host not in HOSTS:
            results.append(SlotResult(host, "error", None, "", f"no doctrine slot for host {host!r}"))
            continue
        try:
            path = Path((paths or {}).get(host) or slot_path(host, home, env))
            if claude_raw is None or rules_raw is None:
                results.append(SlotResult(host, "no-live-copy", path, "", f"{live} is incomplete"))
            elif host == "grok":
                covered = (_claude_covers(_host_dir("claude", home, env), claude_raw, rules_raw)
                           and _grok_scan_on(_host_dir("grok", home, env), env))
                results.append(_grok_apply(path, live, covered, check))
            else:
                results.append(_copy_apply(host, path, claude_raw.decode("utf-8"), rules_raw.decode("utf-8"), live, check))
        except (OSError, ValueError) as exc:
            results.append(SlotResult(host, "error", None, "", str(exc)))
    return results


def remove_slots(hosts: Iterable[str], settings_home, home=None, env: Optional[Mapping[str, str]] = None,
                 paths: Optional[Mapping[str, Path]] = None) -> list:
    """Remove our block, link or copy from each host's slot, user text kept; the live copy stays."""
    seed = _seed()
    live = live_dir(settings_home)
    results = []
    for host in hosts:
        if host not in HOSTS:
            results.append(SlotResult(host, "error", None, "", f"no doctrine slot for host {host!r}"))
            continue
        try:
            path = Path((paths or {}).get(host) or slot_path(host, home, env))
            mode = "link" if host == "grok" else "copy"
            if host == "grok":
                state, _ = _grok_state(path, live / DOCTRINE_FILE)
                if state == "absent":
                    results.append(SlotResult(host, "absent", path, mode))
                elif state in ("user", "half"):
                    status = "user-file" if state == "user" else "half-marker"
                    results.append(SlotResult(host, status, path, mode, "left untouched"))
                else:
                    blocked = _refused(path, "grok doctrine slot removal")
                    if blocked:
                        results.append(SlotResult(host, "refused", path, mode, blocked))
                    else:
                        path.unlink()
                        results.append(SlotResult(host, "removed", path, mode))
                continue
            if _within(path, live):
                results.append(SlotResult(host, "refused", path, mode, "slot resolves into the live copy"))
                continue
            blocked = _refused(path, f"{host} doctrine slot removal")
            if blocked:
                results.append(SlotResult(host, "refused", path, mode, blocked))
                continue
            try:
                results.append(SlotResult(host, seed.unseed_block(path, seed.DOCTRINE_BEGIN, seed.DOCTRINE_END), path, mode))
            except ValueError as exc:
                results.append(SlotResult(host, "half-marker", path, mode, f"{exc}; left untouched"))
        except OSError as exc:
            results.append(SlotResult(host, "error", None, "", str(exc)))
    return results


WRITE_SURFACE = WriteSurfaceDeclaration(
    writer_id="host-doctrine-slots",
    source_module="coordinator_core.install.host_doctrine_slots",
    clauses=(
        StaticClause(
            entries=(
                WriteSurfaceEntry(kind="file-path", path="<settings home>/global-doctrine/{AGENTS.md,rules/rules.md,doctrine.md}", reason="refresh_live_copy: atomic per-file replace from the doctrine source (AGENTS.md, else legacy CLAUDE.md); a stale live CLAUDE.md is unlinked"),
                WriteSurfaceEntry(kind="file-path", path="<home>/.codex/AGENTS.md (or $CODEX_HOME, or a nonblank AGENTS.override.md)", reason="apply_slots: merges the managed doctrine block; text outside the markers kept"),
                WriteSurfaceEntry(kind="file-path", path="<home>/.gemini/GEMINI.md", reason="apply_slots: merges the managed doctrine block; text outside the markers kept"),
                WriteSurfaceEntry(kind="file-path", path="<home>/.vibe/AGENTS.md (or $VIBE_HOME/AGENTS.md)", reason="apply_slots: merges the managed doctrine block; text outside the markers kept"),
                WriteSurfaceEntry(kind="file-path", path="<home>/.config/muse/AGENTS.md (or $XDG_CONFIG_HOME/muse)", reason="apply_slots: merges the managed doctrine block; text outside the markers kept"),
                WriteSurfaceEntry(kind="file-path", path="<home>/.grok/rules/coordinator-global-doctrine.md (or $GROK_HOME/rules)", reason="apply_slots: symlink to the live doctrine.md, a copy where the link is refused; removed when ~/.claude already carries the doctrine"),
            ),
        ),
    ),
)
