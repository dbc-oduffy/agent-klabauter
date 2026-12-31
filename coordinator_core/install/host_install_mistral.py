"""Mistral (Vibe CLI) writer: a managed MCP block (this-repo, reference-library) in config.toml, a managed
instruction block in AGENTS.md, and append-only repo-root trust in trusted_folders.toml.

apply() reads and writes three files under <home>/.vibe (or $VIBE_HOME): the delimited managed block
in config.toml, when a catalog root is supplied the delimited managed block in AGENTS.md that
names that root, and the `trusted` array of trusted_folders.toml. Vibe's MCP shape is an array of
tables — `[[mcp_servers]]` with `name`, `transport`, `url` — so the managed block renders that shape
and a foreign entry is any element of `mcp_servers` outside it with a managed `name`. It never
writes hooks.toml (hook delivery is the SessionStart installer's) and never overwrites a foreign
entry: when one exists the pair is reported present (both, same urls) or drift, and
config.toml is left byte-identical. A block that still holds the retired example-retrieval-repo entry is rewritten in
place; a foreign example-retrieval-repo entry stays, with a note.
Everything outside a managed block is preserved byte for byte, so a repeat apply leaves all files
byte-identical. The trust write only inserts entries (and a comma after a last entry that lacks
one): a root already in `trusted` or `untrusted` is never added, nothing is dropped or reordered,
and a file that does not parse, or whose edit would not re-parse to the old entries plus the new
ones, is left untouched with a note. Works with no vibe CLI on the box.
"""
from __future__ import annotations

import json
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Mapping, Optional

from coordinator_core.install.write_surface import StaticClause, WriteSurfaceDeclaration, WriteSurfaceEntry
from coordinator_core.install.host_targets import (HOST_MISTRAL, RETIRED_MCP_SERVER_NAME, HostPlan, foreign_differences,
                                                   plan, retired_entry_note, server_urls)
from coordinator_core.install.host_install_agy import HostInstallRefused  # shared exception type
from coordinator_core.install.host_install_grok import default_checkouts as _default_checkouts

TRUSTED_FILE = "trusted_folders.toml"

# invariant: installed configs carry these markers, so their text never follows the server names.
BLOCK_BEGIN = f"# >>> coordinator-managed mcp_servers {RETIRED_MCP_SERVER_NAME} >>>"
BLOCK_END = f"# <<< coordinator-managed mcp_servers {RETIRED_MCP_SERVER_NAME} <<<"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = "8767"

#: mcp status values (names mirror host_install_codex so setup.py consumes them alike).
MCP_WRITTEN = "written"
MCP_CURRENT = "current"
MCP_WOULD_WRITE = "would-write"
MCP_PRESENT = "present"
MCP_DRIFT = "drift"
MCP_MALFORMED = "malformed"


INSTR_BEGIN = "<!-- >>> coordinator-managed vibe-instructions >>> -->"
INSTR_END = "<!-- <<< coordinator-managed vibe-instructions <<< -->"

INSTR_SKIPPED = "skipped"


@dataclass(frozen=True)
class MistralApply:
    """Outcome of one apply(): the MCP and instruction-block statuses, their files, and notes.

    instructions is INSTR_SKIPPED (and instructions_path None) when no catalog root was supplied.
    """

    mcp: str
    config_path: Path
    notes: tuple[str, ...] = field(default_factory=tuple)
    instructions: str = INSTR_SKIPPED
    instructions_path: Optional[Path] = None
    trusted: str = INSTR_SKIPPED
    trusted_path: Optional[Path] = None

    @property
    def written_paths(self) -> tuple[Path, ...]:
        """Every file this apply wrote (or, under check=True, would write), config.toml first."""
        out = []
        if self.mcp in (MCP_WRITTEN, MCP_WOULD_WRITE):
            out.append(self.config_path)
        if self.instructions in (MCP_WRITTEN, MCP_WOULD_WRITE) and self.instructions_path is not None:
            out.append(self.instructions_path)
        if self.trusted in (MCP_WRITTEN, MCP_WOULD_WRITE) and self.trusted_path is not None:
            out.append(self.trusted_path)
        return tuple(out)

    def footer_rows(self) -> tuple[tuple[str, str], ...]:
        """(component, detail) rows for setup's aggregate change footer: only files actually written, with their exact paths."""
        rows = []
        if self.mcp == MCP_WRITTEN:
            rows.append(("host:mistral", f"{self.config_path}: managed project-rag MCP block {MCP_WRITTEN}"))
        if self.instructions == MCP_WRITTEN and self.instructions_path is not None:
            rows.append(("host:mistral", f"{self.instructions_path}: managed instruction block {MCP_WRITTEN}"))
        if self.trusted == MCP_WRITTEN and self.trusted_path is not None:
            rows.append(("host:mistral", f"{self.trusted_path}: repo roots appended to trusted"))
        return tuple(rows)


def render_instruction_block(catalog_root: Path, begin: str = INSTR_BEGIN, end: str = INSTR_END) -> str:
    """The managed AGENTS.md block, newline-terminated: names the selected full catalog root."""
    root = str(catalog_root)
    return (
        f"{begin}\n"
        f"Coordinator skill catalog (full): {root}\n"
        f"A skill is `{root}/<name>/SKILL.md`; read it before using the skill.\n"
        f"`${{CLAUDE_PLUGIN_ROOT}}` in a skill or command means {Path(root).parent}\n"
        f"{end}\n"
    )


def _apply_instructions(hp: HostPlan, catalog_root: Optional[Path], check: bool, notes: list[str]) -> str:
    if catalog_root is None:
        return INSTR_SKIPPED
    path = hp.instructions_path
    try:
        text = path.read_bytes().decode("utf-8") if path.exists() else ""
    except (OSError, UnicodeDecodeError) as exc:
        notes.append(f"{path}: unreadable ({exc}); left untouched")
        return MCP_MALFORMED
    before, block, after = split_block(text, INSTR_BEGIN, INSTR_END)
    if block is None and (INSTR_BEGIN in text or INSTR_END in text):
        notes.append(f"{path}: managed instruction block is incomplete; left untouched")
        return MCP_MALFORMED
    wanted = render_instruction_block(catalog_root)
    if block == wanted:
        return MCP_CURRENT
    if check:
        return MCP_WOULD_WRITE
    if block is not None:
        _atomic_write(path, before + wanted + after)
    else:
        sep = "" if not text else ("\n" if text.endswith("\n") else "\n\n")
        _atomic_write(path, text + sep + wanted)
    return MCP_WRITTEN


def expected_url(env: Mapping[str, str]) -> str:
    """The daemon's base MCP url: PROJECT_RAG_HTTP_HOST/PORT over the 127.0.0.1:8767 default."""
    host = env.get("PROJECT_RAG_HTTP_HOST") or DEFAULT_HOST
    port = env.get("PROJECT_RAG_HTTP_PORT") or DEFAULT_PORT
    return f"http://{host}:{port}/mcp"


def render_block(url: str) -> str:
    """The managed block text for the daemon at base ``url``, newline-terminated, with TOML-escaped urls.

    Vibe loads `[[mcp_servers]]` array-of-tables entries (name + transport + url); `http` and
    `streamable-http` transports are equivalent for this server, streamable-http is the canonical
    spelling per `vibe mcp add`.
    """
    entries = "".join(
        f'[[mcp_servers]]\nname = "{name}"\ntransport = "streamable-http"\nurl = {json.dumps(at)}\n'
        for name, at in server_urls(url).items()
    )
    return f"{BLOCK_BEGIN}\n{entries}{BLOCK_END}\n"


def split_block(text: str, begin: str = BLOCK_BEGIN, end_marker: str = BLOCK_END) -> tuple[str, Optional[str], str]:
    """(before, managed block or None, after); the block spans BEGIN line through END line."""
    start = text.find(begin)
    if start < 0:
        return text, None, ""
    end = text.find(end_marker, start)
    if end < 0:
        return text, None, ""
    stop = text.find("\n", end)
    stop = len(text) if stop < 0 else stop + 1
    return text[:start], text[start:stop], text[stop:]


def _entry_urls(data: dict) -> dict[str, Optional[str]]:
    """``{name: url or None}`` for every named `mcp_servers` entry; the first of a repeated name wins."""
    urls: dict[str, Optional[str]] = {}
    for entry in data.get("mcp_servers") or []:
        if isinstance(entry, dict) and isinstance(entry.get("name"), str):
            urls.setdefault(entry["name"], entry.get("url"))
    return urls


#: Keys Vibe warns about when they appear inside a [[models]] entry (2026-11-28 probe: the CLI
#: names them verbatim as "is not a Vibe setting"). An entry with no `name` is ignored outright
#: ("no such model is available") — the alias-only stub shape.
_MODEL_UNKNOWN_KEYS = frozenset({"active_model", "bypass_tool_permissions", "applied_migrations"})


def _config_health(text: str, path: Path, notes: list[str]) -> None:
    """Report (never fix) operator config problems Vibe will warn about at startup.

    Parse-level breakage is caught by the caller's tomllib check; this catches entries that parse
    but that Vibe ignores, so an install over a broken config surfaces the defect instead of
    leaving the operator to find it in CLI warnings.
    """
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return  # caller already reports this
    for entry in data.get("models") or []:
        if not isinstance(entry, dict):
            continue
        alias = entry.get("alias") or entry.get("name") or "?"
        if not entry.get("name"):
            notes.append(f"{path}: model entry '{alias}' has no name; Vibe ignores it (remove it or add name = ...)")
        unknown = sorted(set(entry) & _MODEL_UNKNOWN_KEYS)
        if unknown:
            notes.append(f"{path}: model entry '{alias}' has non-Vibe keys ({', '.join(unknown)}); Vibe warns and ignores them")


def _atomic_write(path: Path, data: str) -> None:
    # Trap: these are the operator's own host configs, outside the install territory, so the
    # machine-mutation switch must reach them; temp paths are allowed (tests root home in tmp_path).
    from coordinator_core.install import substrate as _substrate_mod

    blocked = _substrate_mod._refuse_machine_mutation(str(path), what="mistral host config write", check_temp_path=False)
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


def _apply_mcp(hp: HostPlan, url: str, check: bool, notes: list[str]) -> str:
    try:
        text = hp.config_path.read_bytes().decode("utf-8") if hp.config_path.exists() else ""
    except (OSError, UnicodeDecodeError) as exc:
        notes.append(f"{hp.config_path}: unreadable ({exc}); left untouched")
        return MCP_MALFORMED
    before, block, after = split_block(text)
    if block is None and BLOCK_BEGIN in text:
        notes.append(f"{hp.config_path}: managed block has no END marker; left untouched")
        return MCP_MALFORMED
    foreign_text = before + after
    try:
        found = _entry_urls(tomllib.loads(foreign_text))
    except tomllib.TOMLDecodeError as exc:
        notes.append(f"{hp.config_path}: not valid TOML ({exc}); left untouched")
        return MCP_MALFORMED
    _config_health(foreign_text, hp.config_path, notes)
    urls = server_urls(url)
    if any(name in found for name in urls):
        if block is not None:
            notes.append(f"{hp.config_path}: managed block coexists with a foreign entry of the same name; left untouched")
        differences = foreign_differences(hp.config_path, found, urls)
        notes.extend(differences)
        return MCP_DRIFT if differences else MCP_PRESENT
    if RETIRED_MCP_SERVER_NAME in found:
        notes.append(retired_entry_note(hp.config_path))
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


def _trust_key(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def _quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _scan_array(text: str, open_idx: int) -> Optional[tuple[int, int, bool, int]]:
    """Walk the TOML array opened at text[open_idx] == '['.

    Returns (close index, end of the last element or -1, a comma follows it, end of that comma), or
    None for anything but plain string elements, comments and commas (multi-line strings, nesting).
    """
    i, n = open_idx + 1, len(text)
    last_end, comma, comma_end = -1, False, -1
    while i < n:
        ch = text[i]
        if ch in " \t\r\n":
            i += 1
        elif ch == "#":
            nl = text.find("\n", i)
            i = n if nl < 0 else nl + 1
        elif ch == ",":
            if last_end >= 0 and not comma:
                comma, comma_end = True, i + 1
            i += 1
        elif ch == "]":
            return i, last_end, comma, comma_end
        elif ch in "\"'":
            if text.startswith(ch * 3, i):
                return None
            j = i + 1
            while j < n and text[j] != ch and text[j] != "\n":
                j += 2 if (ch == '"' and text[j] == "\\") else 1
            if j >= n or text[j] != ch:
                return None
            last_end, comma, comma_end = j + 1, False, -1
            i = j + 1
        else:
            return None
    return None


def _insert_trusted(text: str, entries: list[str]) -> Optional[str]:
    """`text` with `entries` added to its top-level `trusted` array, every other byte kept.

    Missing key: a `trusted` array is prepended. None when the array cannot be scanned.
    """
    nl = "\r\n" if "\r\n" in text else "\n"
    quoted = [_quote(e) for e in entries]
    m = re.search(r"^trusted[ \t]*=[ \t]*\[", text, re.MULTILINE)
    if m is None:
        body = f"trusted = [{nl}" + "".join(f"    {q},{nl}" for q in quoted) + f"]{nl}"
        return body + (nl + text if text.strip() else "")
    open_idx = m.end() - 1
    scanned = _scan_array(text, open_idx)
    if scanned is None:
        return None
    close, last_end, comma, comma_end = scanned
    line_start = text.rfind("\n", 0, close) + 1
    own_line = not text[line_start:close].strip() and "\n" in text[open_idx:close]
    if own_line:
        indent = "    "
        if last_end >= 0:
            prev = text.rfind("\n", 0, last_end) + 1
            indent = text[prev:last_end][: len(text[prev:last_end]) - len(text[prev:last_end].lstrip())] or indent
        add = "".join(f"{indent}{q},{nl}" for q in quoted)
        if last_end >= 0 and not comma:
            return text[:last_end] + "," + text[last_end:line_start] + add + text[line_start:]
        return text[:line_start] + add + text[line_start:]
    if last_end < 0:
        return text[: open_idx + 1] + ", ".join(quoted) + text[open_idx + 1:]
    if comma:
        return text[:comma_end] + "".join(f" {q}," for q in quoted) + text[comma_end:]
    return text[:last_end] + "".join(f", {q}" for q in quoted) + text[last_end:]


def _apply_trusted(hp: HostPlan, roots: Iterable[Path], check: bool, notes: list[str]) -> str:
    """Add each missing repo root to the `trusted` array of trusted_folders.toml, insert-only."""
    path = hp.config_path.parent / TRUSTED_FILE
    wanted: list[str] = []
    for root in roots:
        s = str(root)
        if s not in wanted:
            wanted.append(s)
    if not wanted:
        return MCP_CURRENT
    try:
        text = path.read_bytes().decode("utf-8") if path.exists() else ""
        doc = tomllib.loads(text)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        notes.append(f"{path}: unreadable or not valid TOML ({exc}); left untouched")
        return MCP_MALFORMED
    trusted, untrusted = doc.get("trusted", []), doc.get("untrusted", [])
    if not all(isinstance(v, list) and all(isinstance(e, str) for e in v) for v in (trusted, untrusted)):
        notes.append(f"{path}: trusted/untrusted are not string arrays; left untouched")
        return MCP_MALFORMED
    held = {_trust_key(e) for e in trusted}
    refused = {_trust_key(e) for e in untrusted}
    missing: list[str] = []
    for s in wanted:
        k = _trust_key(s)
        if k in refused:
            notes.append(f"{path}: {s} is in untrusted; not trusted")
        elif k not in held:
            missing.append(s)
    if not missing:
        return MCP_CURRENT
    if check:
        return MCP_WOULD_WRITE
    new_text = _insert_trusted(text, missing)
    try:
        after = tomllib.loads(new_text) if new_text is not None else None
    except tomllib.TOMLDecodeError:
        after = None
    expected = {k: v for k, v in doc.items() if k != "trusted"}
    if after is None or after.get("trusted") != [*trusted, *missing] or {k: v for k, v in after.items() if k != "trusted"} != expected:
        notes.append(f"{path}: cannot append to its trusted array safely; left untouched")
        return MCP_MALFORMED
    _atomic_write(path, new_text)
    return MCP_WRITTEN


def apply(
    home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    check: bool = False,
    platform: Optional[str] = None,
    catalog_root: Optional[Path] = None,
    checkouts: Optional[Iterable[Path]] = None,
) -> MistralApply:
    """Install the Mistral (Vibe) managed MCP block, the AGENTS.md instruction block naming
    `catalog_root` when given, and this box's repo roots (`checkouts`, default
    host_install_grok.default_checkouts) appended to trusted_folders.toml; check=True writes nothing."""
    env = os.environ if env is None else env
    hp = plan(HOST_MISTRAL, home, env, platform)
    notes: list[str] = []
    mcp = _apply_mcp(hp, expected_url(env), check, notes)
    instructions = _apply_instructions(hp, catalog_root, check, notes)
    trusted = _apply_trusted(hp, _default_checkouts() if checkouts is None else checkouts, check, notes)
    return MistralApply(
        mcp, hp.config_path, tuple(notes), instructions,
        hp.instructions_path if catalog_root is not None else None,
        trusted, hp.config_path.parent / TRUSTED_FILE,
    )


WRITE_SURFACE = WriteSurfaceDeclaration(
    writer_id="host-install-mistral",
    source_module="coordinator_core.install.host_install_mistral",
    clauses=(
        StaticClause(
            entries=(
                WriteSurfaceEntry(kind="file-path", path="<home>/.vibe/config.toml (or $VIBE_HOME/config.toml)", reason="_apply_mcp: merges the managed project-rag MCP block into the Vibe config"),
                WriteSurfaceEntry(kind="file-path", path="<home>/.vibe/AGENTS.md (or $VIBE_HOME/AGENTS.md)", reason="_apply_instructions: merges the managed instruction block naming the catalog root"),
                WriteSurfaceEntry(kind="file-path", path="<home>/.vibe/trusted_folders.toml (or $VIBE_HOME/trusted_folders.toml)", reason="_apply_trusted: appends this box's missing repo roots to the trusted array, insert-only"),
            ),
        ),
    ),
)
