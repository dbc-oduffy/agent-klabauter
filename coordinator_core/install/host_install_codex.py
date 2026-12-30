"""Codex writer: a managed MCP block in config.toml for the this-repo and reference-library servers.

apply() reads and writes one config file: the delimited managed block in $CODEX_HOME/config.toml.
It never writes hooks.json (wiring is DoE's, and an edit would break
Codex's hook-hash trust) and never touches a live foreign entry of either name: when one exists the
pair is reported present (both, same urls) or drift, and config.toml is left byte-identical.
A block that still holds the retired example-retrieval-repo entry is rewritten in place; a live foreign example-retrieval-repo entry
stays, with a note. A url-less entry of any of the three names whose absolute launcher path is missing is dead: it is
replaced by the managed block after the prior file is saved beside config.toml as config.toml.bak-<stamp>.
Everything outside the managed block is preserved byte for byte.
"""
from __future__ import annotations

import json
import os
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Optional

from coordinator_core.install.write_surface import StaticClause, WriteSurfaceDeclaration, WriteSurfaceEntry
from coordinator_core.install.host_targets import (HOST_CODEX, RETIRED_MCP_SERVER_NAME, HostPlan, foreign_differences,
                                                   plan, retired_entry_note, server_urls)

# invariant: installed configs carry these markers, so their text never follows the server names.
BLOCK_BEGIN = f"# >>> coordinator-managed mcp_servers.{RETIRED_MCP_SERVER_NAME} >>>"
BLOCK_END = f"# <<< coordinator-managed mcp_servers.{RETIRED_MCP_SERVER_NAME} <<<"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = "8767"

#: mcp status values.
MCP_WRITTEN = "written"
MCP_CURRENT = "current"
MCP_WOULD_WRITE = "would-write"
MCP_PRESENT = "present"
MCP_DRIFT = "drift"
MCP_REPLACED = "replaced"
MCP_WOULD_REPLACE = "would-replace"
MCP_MALFORMED = "malformed"


@dataclass(frozen=True)
class CodexApply:
    """Outcome of one apply(): the MCP status plus human-readable notes."""

    mcp: str
    config_path: Path
    notes: tuple[str, ...] = field(default_factory=tuple)


def expected_url(env: Mapping[str, str]) -> str:
    """The daemon's base MCP url: PROJECT_RAG_HTTP_HOST/PORT over the 127.0.0.1:8767 default."""
    host = env.get("PROJECT_RAG_HTTP_HOST") or DEFAULT_HOST
    port = env.get("PROJECT_RAG_HTTP_PORT") or DEFAULT_PORT
    return f"http://{host}:{port}/mcp"


def render_block(url: str) -> str:
    """The managed block text for the daemon at base ``url``, newline-terminated, with TOML-escaped urls."""
    tables = "".join(f"[mcp_servers.{name}]\nurl = {json.dumps(at)}\n" for name, at in server_urls(url).items())
    return f"{BLOCK_BEGIN}\n{tables}{BLOCK_END}\n"


def _split_block(text: str) -> tuple[str, Optional[str], str]:
    """(before, managed block or None, after); the block spans BEGIN line through END line."""
    start = text.find(BLOCK_BEGIN)
    if start < 0:
        return text, None, ""
    end = text.find(BLOCK_END, start)
    if end < 0:
        return text, None, ""
    stop = text.find("\n", end)
    stop = len(text) if stop < 0 else stop + 1
    return text[:start], text[start:stop], text[stop:]


class HostInstallRefused(RuntimeError):
    """A real host-config write refused by COORDINATOR_DISABLE_MACHINE_MUTATION."""


def _atomic_write(path: Path, data: str) -> None:
    # Trap: these are the operator's own host configs, outside the install territory, so the
    # machine-mutation switch must reach them; temp paths are allowed (tests root home in tmp_path).
    from coordinator_core.install import substrate as _substrate_mod

    blocked = _substrate_mod._refuse_machine_mutation(str(path), what="codex host config write", check_temp_path=False)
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


def _is_dead_launcher(entry: object) -> bool:
    """True for a url-less stdio entry whose absolute `command` path no longer exists."""
    if not isinstance(entry, dict) or entry.get("url") or not isinstance(entry.get("command"), str):
        return False
    command = entry["command"]
    path = Path(command).expanduser()
    return path.is_absolute() and not path.exists()


def _is_entry_header(line: str, names: list[str]) -> bool:
    s = line.strip().replace(" ", "")
    return any(s.startswith(f"[mcp_servers.{n}{c}") for name in names for n in (name, f'"{name}"') for c in ("]", "."))


def _drop_entry_tables(text: str, names: list[str]) -> str:
    """Remove every [mcp_servers.<name>] table (and subtable) section of `names` from `text`."""
    out: list[str] = []
    skipping = False
    for line in text.splitlines(keepends=True):
        if line.lstrip().startswith("["):
            skipping = _is_entry_header(line, names)
        if not skipping:
            out.append(line)
    return "".join(out)


def _strip_foreign_entries(before: str, after: str, data: dict, names: list[str]) -> Optional[tuple[str, str]]:
    """(before, after) without the foreign tables of `names`, or None when one is not a plain table we can cut."""
    new_before, new_after = _drop_entry_tables(before, names), _drop_entry_tables(after, names)
    try:
        rest = tomllib.loads(new_before + new_after)
    except tomllib.TOMLDecodeError:
        return None
    expected = {k: v for k, v in data.items() if k != "mcp_servers"}
    servers = {k: v for k, v in (data.get("mcp_servers") or {}).items() if k not in names}
    if servers:
        expected["mcp_servers"] = servers
    return (new_before, new_after) if rest == expected else None


KEEP_BACKUPS = 3


def _prune_backups(config_path: Path) -> None:
    prefix = f"{config_path.name}.bak-"
    try:
        backups = sorted(
            (p for p in config_path.parent.iterdir() if p.is_file() and p.name.startswith(prefix)),
            key=lambda p: p.name,
            reverse=True,
        )
    except OSError:
        return
    for old in backups[KEEP_BACKUPS:]:
        try:
            old.unlink()
        except OSError:
            pass


def _replace_dead_entries(hp, url, check, notes, text, block, stripped, dead: dict) -> str:
    new_before, new_after = stripped
    if check:
        notes.extend(f"{hp.config_path}: foreign {name} entry points at a missing launcher ({entry['command']}); would be replaced by the managed block" for name, entry in dead.items())
        return MCP_WOULD_REPLACE
    stamp = time.strftime("%Y%m%dT%H%M%S")
    backup = hp.config_path.with_name(f"{hp.config_path.name}.bak-{stamp}")
    _atomic_write(backup, text)
    _prune_backups(hp.config_path)
    wanted = render_block(url)
    if block is not None:
        _atomic_write(hp.config_path, new_before + wanted + new_after)
    else:
        body = new_before + new_after
        sep = "" if not body else ("\n" if body.endswith("\n") else "\n\n")
        _atomic_write(hp.config_path, body + sep + wanted)
    notes.extend(f"{hp.config_path}: foreign {name} entry pointed at a missing launcher ({entry['command']}); replaced by the managed block, prior file saved as {backup.name}" for name, entry in dead.items())
    return MCP_REPLACED


def _apply_mcp(hp: HostPlan, url: str, check: bool, notes: list[str]) -> str:
    try:
        text = hp.config_path.read_bytes().decode("utf-8") if hp.config_path.exists() else ""
    except (OSError, UnicodeDecodeError) as exc:
        notes.append(f"{hp.config_path}: unreadable ({exc}); left untouched")
        return MCP_MALFORMED
    before, block, after = _split_block(text)
    if block is None and BLOCK_BEGIN in text:
        notes.append(f"{hp.config_path}: managed block has no END marker; left untouched")
        return MCP_MALFORMED
    foreign_text = before + after
    try:
        data = tomllib.loads(foreign_text)
    except tomllib.TOMLDecodeError as exc:
        notes.append(f"{hp.config_path}: not valid TOML ({exc}); left untouched")
        return MCP_MALFORMED
    urls = server_urls(url)
    servers = data.get("mcp_servers") or {}
    dead = {name: servers[name] for name in (*urls, RETIRED_MCP_SERVER_NAME) if _is_dead_launcher(servers.get(name))}
    stripped = _strip_foreign_entries(before, after, data, list(dead)) if dead else None
    if stripped is None:
        dead = {}
    if any(name in servers and name not in dead for name in urls):
        if block is not None:
            notes.append(f"{hp.config_path}: managed block coexists with a foreign entry of the same name; left untouched")
        found = {name: e.get("url") if isinstance(e := servers[name], dict) else None for name in urls if name in servers}
        differences = foreign_differences(hp.config_path, found, urls)
        notes.extend(differences)
        return MCP_DRIFT if differences else MCP_PRESENT
    if RETIRED_MCP_SERVER_NAME in servers and RETIRED_MCP_SERVER_NAME not in dead:
        notes.append(retired_entry_note(hp.config_path))
    if stripped is not None:
        return _replace_dead_entries(hp, url, check, notes, text, block, stripped, dead)
    wanted = render_block(url)
    if block == wanted:
        return MCP_CURRENT
    if check:
        return MCP_WOULD_WRITE
    if block is not None:
        _atomic_write(hp.config_path, before + wanted + after)
    else:
        sep = "" if not text else ("\n" if text.endswith("\n") else "\n\n")
        _atomic_write(hp.config_path, text + sep + wanted)
    return MCP_WRITTEN


def apply(
    home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    check: bool = False,
    platform: Optional[str] = None,
) -> CodexApply:
    """Install the Codex managed MCP block; check=True writes nothing."""
    env = os.environ if env is None else env
    hp = plan(HOST_CODEX, home, env, platform)
    notes: list[str] = []
    mcp = _apply_mcp(hp, expected_url(env), check, notes)
    return CodexApply(mcp, hp.config_path, tuple(notes))


WRITE_SURFACE = WriteSurfaceDeclaration(
    writer_id="host-install-codex",
    source_module="coordinator_core.install.host_install_codex",
    clauses=(
        StaticClause(
            entries=(
                WriteSurfaceEntry(kind="file-path", path="<home>/.codex/config.toml (or $CODEX_HOME/config.toml)", reason="_apply_mcp: merges the managed project-rag MCP servers block into the Codex config"),
            ),
        ),
    ),
)
