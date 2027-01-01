#!/usr/bin/env python3
"""Deterministic coordinator-plugin to host-plugin tree translator, driven by unimatrix-host-map.json.

`generate(plugin_root, out_dir, host)` reads a Claude plugin source tree and writes the host's
plugin tree: same inputs give the same bytes on every OS (pathlib only, sorted traversal, LF text,
no symlinks). Anything the host table cannot translate is listed in UNMAPPED.json at the tree root.
Stdlib only; no subprocess, no LLM step.

agy hooks.json is a top-level object keyed by hook name, each value {"<Event>": [...]} (shape from
the agy 1.4.12 strict-validate relay; no agy doc on the build box). `agy plugin validate` proves the
file loads, not that a hook fires: ${PLUGIN_ROOT} expansion and a guard running need a live agy
session, which nothing here covers.
"""
from __future__ import annotations

import json
import os
import posixpath
import re
import shlex
import shutil
from pathlib import Path

TABLE_NAME = "unimatrix-host-map.json"
UNMAPPED_NAME = "UNMAPPED.json"
TOKEN_RE = re.compile(r"\$\{CLAUDE_PLUGIN_ROOT\}|\$CLAUDE_PLUGIN_ROOT\b")
TOOL_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
SKIP_NAMES = frozenset({"__pycache__", ".DS_Store", ".git"})
DOCTRINE_NAMES = ("AGENTS.md", "CLAUDE.md")
RULES_SOURCE = "global-doctrine/rules/rules.md"
NO_MAP = "host has no mapping table entry"
CORE_SKILLS_LIST = "codex-core-skills.txt"


def resident_core_names(skills_root) -> set[str]:
    """Read the installed core manifest for Muse and Agy; resolve command aliases."""
    path = Path(skills_root) / CORE_SKILLS_LIST
    remedy = "repair the selected --plugin-root, then rerun unimatrix-install.py --enroll-runtime"
    try:
        names = [line.split("#", 1)[0].strip() for line in path.read_text(encoding="utf-8").splitlines()]
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"core skills list unreadable: {path}; {remedy}") from exc
    names = [name for name in names if name]
    if not names or any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", name) for name in names):
        raise ValueError(f"core skills list empty or malformed: {path}; {remedy}")
    return {"merging-to-main" if name == "merge-to-main" else name for name in names}


def validate_core_sources(skills_root, wanted, available) -> None:
    """Refuse a missing or unprojectable core source before replacing the resident inventory."""
    missing = wanted - set(available)
    if missing:
        raise ValueError(f"core skills unresolved in {skills_root}: {', '.join(sorted(missing))}; "
                         "repair the selected --plugin-root, then rerun unimatrix-install.py --enroll-runtime")


def load_table():
    """The per-host mapping table, read from beside this file."""
    return json.loads((Path(__file__).resolve().with_name(TABLE_NAME)).read_text(encoding="utf-8"))


def _is_text(data) -> bool:
    if b"\x00" in data:
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _lf(text):
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text if not text or text.endswith("\n") else text + "\n"


def _json_bytes(obj) -> bytes:
    return (json.dumps(obj, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _walk(root):
    """Files under root as (posix rel path, Path), sorted by rel path; symlinks and junk are skipped."""
    found = []
    for p in root.rglob("*"):
        rel = p.relative_to(root)
        if SKIP_NAMES & set(rel.parts) or p.suffix == ".pyc" or p.is_symlink() or not p.is_file():
            continue
        found.append((rel.as_posix(), p))
    return sorted(found, key=lambda t: t[0])


def _split_frontmatter(text):
    """(frontmatter lines, body) for a leading `---` block, else (None, text)."""
    lines = text.split("\n")
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                return lines[1:i], "\n".join(lines[i + 1:])
    return None, text


def _join_frontmatter(head, body):
    return "---\n" + "\n".join(head) + "\n---\n" + body.lstrip("\n") if head else body


def _field(head, key):
    for i, line in enumerate(head):
        if re.match(rf"{re.escape(key)}\s*:", line):
            return i, line.split(":", 1)[1].strip().strip("\"'")
    return None, None


def _ensure_description(head, body, fallback) -> None:
    """Add a one-line `description:` (first prose line of body, else fallback) when absent or empty; agy skips an item without one."""
    i, val = _field(head, "description")
    if val:
        return
    if i is not None:
        del head[i]
    first = next((ln.strip().lstrip("#>-* ").strip() for ln in body.split("\n")
                  if ln.strip().lstrip("#>-* ").strip()), "") or fallback
    head.append(f"description: {json.dumps(first[:200], ensure_ascii=False)}")


class _Plan:
    """Collects translated files and the unmapped report; writes nothing until finished."""

    def __init__(self, cfg, token_suffixes) -> None:
        self.cfg = cfg
        self.host = ""
        self.files = {}
        self.unmapped = set()
        self.command_skill_outs = set()
        self.suffixes = tuple(token_suffixes)
        self.core_names = None
        self.core_sources = set()

    def miss(self, kind, source, reason) -> None:
        self.unmapped.add((kind, source, reason))

    def put(self, rel, data, kind, source) -> bool:
        if rel in self.files:
            self.miss(kind, source, f"output path {rel} already produced by another source")
            return False
        self.files[rel] = data
        return True

    def rewrite(self, text) -> str:
        return TOKEN_RE.sub(lambda _m: self.cfg["plugin_root_token"], text)

    def put_file(self, rel, src_path, kind, source) -> bool:
        """Copy one source file; text is LF-normalised and gets the plugin-root token rewritten."""
        data = src_path.read_bytes()
        if _is_text(data):
            text = _lf(data.decode("utf-8"))
            if rel.endswith(self.suffixes):
                text = self.rewrite(text)
            data = text.encode("utf-8")
        return self.put(rel, data, kind, source)


def _doctrine_source(plugin_root) -> "tuple | None":
    """(root, repo-relative doctrine source) for the first root holding global-doctrine/AGENTS.md, else legacy CLAUDE.md; None when none does."""
    base = plugin_root
    for root in (base.parent, base, base.parent / "templates", base / "templates"):
        for name in DOCTRINE_NAMES:
            if (root / "global-doctrine" / name).is_file():
                return root, f"global-doctrine/{name}"
    return None


def _doctrine_text(plugin_root) -> "str | None":
    found = _doctrine_source(plugin_root)
    if found is None:
        return None
    root, rel = found
    parts = [_lf((root / s).read_text(encoding="utf-8")) for s in (rel, RULES_SOURCE) if (root / s).is_file()]
    return "\n".join(parts)


def _inventory(plugin_root) -> list:
    """(kind, rel source) of every translatable item, for a host whose table is empty."""
    items = []
    for kind, sub in (("agent", "agents"), ("command", "commands")):
        d = plugin_root / sub
        if d.is_dir():
            items += [(kind, f"{sub}/{rel}") for rel, _ in _walk(d) if rel.endswith(".md")]
    skills = plugin_root / "skills"
    if skills.is_dir():
        items += [("skill", f"skills/{c.name}") for c in sorted(skills.iterdir(), key=lambda c: c.name)
                  if not c.is_symlink()]
    if (plugin_root / "hooks" / "hooks.json").is_file():
        items.append(("hooks", "hooks/hooks.json"))
    found = _doctrine_source(plugin_root)
    if found is not None:
        items.append(("rules", found[1]))
    return items


def _map_model(value, cfg):
    """(agy tier, None) or (None, reason)."""
    tiers = cfg["tiers"]
    if value in tiers:
        if tiers[value] is None:
            return None, f"tier {value!r} has no agy value"
        return tiers[value], None
    if value in cfg["valid_tiers"]:
        return value, None
    return None, f"model {value!r} is not a known tier"


def _map_agent_tools(head, src, plan) -> bool:
    """Rewrite `tools:` (inline list, comma string or block list) to agy native names; returns True when any source tool is `mcp__*`."""
    i, _ = _field(head, "tools")
    if i is None:
        return False
    end = i + 1
    while end < len(head) and re.match(r"\s+\S|\s*-\s", head[end]):
        end += 1
    raw = " ".join([head[i].split(":", 1)[1]] + [ln.strip().lstrip("-") for ln in head[i + 1:end]])
    names = [t.strip().strip("\"'") for t in raw.strip().strip("[]").replace(",", " ").split()]
    has_mcp = any(t.startswith("mcp__") for t in names)
    mapped = []
    for t in names:
        native = _native_tools(plan.cfg, t)
        if not native:
            plan.miss("agent-tool", src, f"tool {t!r} has no agy name; dropped")
        mapped.extend(n for n in native if n not in mapped)
    if mapped:
        mapped.extend(n for n in plan.cfg.get("always_tools", []) if n not in mapped)
    head[i:end] = [f"tools: [{', '.join(mapped)}]"] if mapped else []
    return has_mcp


def _native_tools(cfg, tool) -> list:
    """Native names for one Claude tool token: a `tools` entry (str or list), or `mcp_tools` for any `mcp__*` name; empty when unmapped."""
    native = cfg["tools"].get(tool)
    if native is None and tool.startswith("mcp__"):
        native = cfg.get("mcp_tools")
    return [native] if isinstance(native, str) else list(native or [])


def _agents(plan, plugin_root) -> None:
    d = plugin_root / "agents"
    if not d.is_dir():
        return
    for rel, p in _walk(d):
        src = f"agents/{rel}"
        if not rel.endswith(".md"):
            plan.miss("agent", src, "not a markdown agent file")
            continue
        text = plan.rewrite(_lf(p.read_text(encoding="utf-8")))
        head, body = _split_frontmatter(text)
        head = list(head or [])
        i, val = _field(head, "model")
        if i is not None:
            new, reason = _map_model(val, plan.cfg)
            if new is None:
                del head[i]
                plan.miss("agent-model", src, reason)
            else:
                head[i] = f"model: {new}"
        has_tools = _field(head, "tools")[0] is not None
        has_mcp = _map_agent_tools(head, src, plan)
        for key, value in plan.cfg.get("agent_frontmatter", {}).items():
            line = f"{key}: {json.dumps(value)}"
            j, _ = _field(head, key)
            if j is None:
                head.append(line)
            else:
                head[j] = line
        if plan.host == "agy" and has_tools and not has_mcp and _field(head, "inheritMcp")[0] is None:
            head.append("inheritMcp: false")
        _ensure_description(head, body, _field(head, "name")[1] or Path(rel).stem)
        text = _join_frontmatter(head, body)
        plan.put(src, text.encode("utf-8"), "agent", src)


def _command_skills(plan, plugin_root) -> None:
    d = plugin_root / "commands"
    if not d.is_dir():
        return
    for rel, p in _walk(d):
        src = f"commands/{rel}"
        if not rel.endswith(".md"):
            plan.miss("command", src, "not a markdown command file")
            continue
        if not plan.cfg["commands_to_skills"]:
            plan.miss("command", src, "host has no command surface")
            continue
        name = "-".join(Path(rel[:-3]).parts)
        if plan.core_names is not None and name not in plan.core_names:
            continue
        out = f"skills/{name}/SKILL.md"
        head, body = _split_frontmatter(plan.rewrite(_lf(p.read_text(encoding="utf-8"))))
        head = list(head or [])
        if (_field(head, "disable-model-invocation")[1] or "").lower() == "true":
            continue
        if plan.core_names is not None and (_field(head, "user-invocable")[1] or "").lower() == "false":
            continue
        i, _ = _field(head, "name")
        if i is None:
            head.insert(0, f"name: {name}")
        else:
            head[i] = f"name: {name}"
        _ensure_description(head, body, name)
        text = _join_frontmatter(head, body)
        plan.command_skill_outs.add(out)
        if len(text.encode("utf-8")) > plan.cfg["max_text_bytes"]:
            _put_split_skill(plan, name, text, src)
        else:
            _put_skill_md(plan, out, text, src)
        if out in plan.files:
            plan.core_sources.add(name)


def _split_text(text, budget) -> list:
    """Pieces of `text` that each encode within `budget` bytes, cut at line ends (mid-line only for a line wider than `budget`) and before an unfenced heading when one sits late in the piece; their concatenation is `text`."""
    pieces, current, size, fenced = [], [], 0, False

    def flush(keep=()):
        nonlocal current, size
        pieces.append("".join(ln for ln, _ in current))
        current = list(keep)
        size = sum(len(ln.encode("utf-8")) for ln, _ in current)

    for line in text.splitlines(keepends=True):
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
            heading = False
        else:
            heading = not fenced and line.startswith("#")
        width = len(line.encode("utf-8"))
        while width > budget:
            head, rest = "", line
            while rest and len((head + rest[0]).encode("utf-8")) <= budget - size:
                head, rest = head + rest[0], rest[1:]
            if not head and not current:
                head, rest = rest[0], rest[1:]
            if head:
                current.append((head, False))
            flush()
            line, width, heading = rest, len(rest.encode("utf-8")), False
        while size + width > budget:
            cut = max((i for i, (_, h) in enumerate(current) if h), default=-1)
            if cut > len(current) // 2:
                kept = current[cut:]
                current = current[:cut]
                flush(kept)
            else:
                flush()
        current.append((line, heading))
        size += width
    if current:
        pieces.append("".join(ln for ln, _ in current))
    return [p for p in pieces if p]


def _put_split_skill(plan, name, text, src) -> None:
    """Write an oversize command skill as SKILL.md plus part-N.md files, each within the cap and each pointing at the next."""
    token = plan.cfg["plugin_root_token"]
    pointer = f"\n\n---\nThis skill continues in `{token}/skills/{name}/part-999.md`. Read it before acting past this point.\n"
    pieces = _split_text(text, plan.cfg["max_text_bytes"] - len(pointer.encode("utf-8")))
    for i, piece in enumerate(pieces):
        if i + 1 < len(pieces):
            piece += pointer.replace("part-999", f"part-{i + 2}")
        rel = f"skills/{name}/SKILL.md" if i == 0 else f"skills/{name}/part-{i + 1}.md"
        plan.put(rel, piece.encode("utf-8"), "skill" if i == 0 else "skill-file", src)


def _put_skill_md(plan, out, text, src) -> None:
    data = text.encode("utf-8")
    cap = plan.cfg["max_text_bytes"]
    if len(data) > cap:
        plan.miss("oversize", src, f"{len(data)} bytes exceeds the {cap}-byte cap")
        return
    plan.put(out, data, "skill", src)


def _skills(plan, plugin_root) -> None:
    d = plugin_root / "skills"
    if not d.is_dir():
        return
    for child in sorted(d.iterdir(), key=lambda c: c.name):
        src = f"skills/{child.name}"
        if child.is_symlink() or SKIP_NAMES & {child.name}:
            continue
        if not child.is_dir() or not (child / "SKILL.md").is_file():
            plan.miss("skill", src, "not a directory holding SKILL.md")
            continue
        if plan.core_names is not None and child.name not in plan.core_names:
            continue
        text = plan.rewrite(_lf((child / "SKILL.md").read_text(encoding="utf-8")))
        head, body = _split_frontmatter(text)
        head = list(head or [])
        if (_field(head, "disable-model-invocation")[1] or "").lower() == "true":
            continue
        if plan.core_names is not None and (_field(head, "user-invocable")[1] or "").lower() == "false":
            continue
        i, name = _field(head, "name")
        name = name or child.name
        if i is None:
            head.insert(0, f"name: {name}")
        out_dir = f"skills/{name}"
        if f"{out_dir}/SKILL.md" in plan.command_skill_outs:
            plan.miss("skill", f"{src}/SKILL.md", f"output path {out_dir}/SKILL.md already produced by another source")
        else:
            _put_skill_md(plan, f"{out_dir}/SKILL.md", _join_frontmatter(head, body), f"{src}/SKILL.md")
        if f"{out_dir}/SKILL.md" in plan.files:
            plan.core_sources.add(child.name)
        for rel, p in _walk(child):
            if rel != "SKILL.md":
                plan.put_file(f"{out_dir}/{rel}", p, "skill-file", f"{src}/{rel}")


def _hook_matcher(matcher, event, plan) -> str:
    mapped = []
    for tok in matcher.split("|"):
        t = tok.strip()
        if MCP_MATCHER_RE.fullmatch(t):
            native = ["call_mcp_tool"]
        elif t in plan.cfg["tools"]:
            native = _native_tools(plan.cfg, t)
        else:
            if TOOL_NAME_RE.fullmatch(t):
                plan.miss("matcher", "hooks/hooks.json", f"{event}: tool {t!r} has no agy name")
            native = [t]
        mapped.extend(n for n in native if n not in mapped)
    return "|".join(mapped)


MCP_MATCHER_RE = re.compile(r"mcp__(?P<server>.+?)__.*")


def _matcher_servers(matcher) -> list:
    """MCP server names a Claude matcher scopes to (`mcp__<server>__...` tokens), in order."""
    found = (MCP_MATCHER_RE.fullmatch(t.strip()) for t in matcher.split("|"))
    return list(dict.fromkeys(m["server"] for m in found if m))


def _flatten_groups(groups, event, plan):
    """agy takes bare command handlers for a non-tool event; a matcher/hooks group is rejected whole."""
    flat = []
    for group in groups:
        if isinstance(group, dict) and isinstance(group.get("hooks"), list):
            if "matcher" in group:
                plan.miss("matcher", "hooks/hooks.json", f"{event}: matcher {group['matcher']!r} dropped; agy {event} takes none")
            flat += group["hooks"]
        else:
            flat.append(group)
    return flat


def _hook_name(event) -> str:
    """agy hook name for one event's handlers: the event in kebab case (PreToolUse -> pre-tool-use)."""
    return re.sub(r"(?<!^)(?=[A-Z])", "-", event).lower()


VIBE_EVENT_MAP = {
    "SessionStart": "session_start",
    "UserPromptSubmit": "pre_agent",
    "PreToolUse": "pre_tool",
    "PostToolUse": "post_tool",
    "Stop": "post_agent",
}
#: Vibe forbids `strict` on session_start, post_agent, notification and session_end; on the
#: escalation-capable types a strict failure denies (fail closed), which is the guard's posture.
VIBE_STRICT_TYPES = frozenset({"pre_tool", "post_tool", "pre_agent"})
VIBE_MAX_HOOKS = 128  # vibe refuses a hooks.toml beyond 128 hooks
VIBE_MAX_HOOK_FILE_BYTES = 64 << 10  # vibe refuses a hooks.toml over 64 KiB
VIBE_SHIM_REL = "hooks/vibe-hook-run.py"
VIBE_SHIM_SOURCE = '''"""vibe hook launcher: runs the settings-home hook-run door with stdin mode `hook`, shell-neutral.

argv: [--quiet] [--host-guard <guard.py> --host vibe] <hook-run args...>. --quiet drops the door's
stderr; --host-guard first asks the host guard (shim, vibe adapter, DIY nag) and answers with its
deny or reasoned ask, else falls through to the door. The Vibe payload (snake_case) differs from
the Claude shape only in the hook_event_name value, which is translated both ways; the door's
Claude verdict becomes Vibe's structured response {decision, reason, system_message,
hook_specific_output}. Vibe has no hook-driven ask surface, so a door ask-with-reason denies with
the reason. Exit 0 on every translated verdict: with hooks.toml strict=true a shim failure denies
(fail closed), and without strict it fail-opens — either way the exit code must not add a second,
different failure. Non-zero door exits other than 2 are forwarded for Vibe's own failure path.
"""
import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path


def settings_home():
    env, base = os.environ.get("COORDINATOR_SETTINGS_HOME"), Path.home()
    new, legacy = base / ".agent-coordinator-settings", base / ".coordinator-claude-settings"
    if env:
        stale = new.exists() and os.path.normcase(os.path.normpath(env)) == os.path.normcase(os.path.normpath(str(legacy)))
        return new if stale else Path(env)
    return legacy if legacy.exists() and not new.exists() else new


def _read_registry_text(path):
    """Registry text without blocking a concurrent replace; plain read only while no engine is importable."""
    try:
        from coordinator_core.shared_read import read_bytes_shared
    except ImportError:
        return path.read_text(encoding="utf-8")
    return read_bytes_shared(path).decode("utf-8")


def engine_root():
    """Published engine root: COORDINATOR_ENGINE_ROOT, else registry key repos.agent_klabauter; None on a miss."""
    env = os.environ.get("COORDINATOR_ENGINE_ROOT")
    if env and Path(env).is_dir():
        return env
    ml = Path(os.environ.get("MACHINE_LOCAL_REGISTRY_DIR") or settings_home() / "machine-local")
    root = None
    for name in ("registry.toml", "registry.local.toml"):
        try:
            data = tomllib.loads(_read_registry_text(ml / name))
        except (OSError, ValueError):
            continue
        repos = data.get("repos")
        root = (repos.get("agent_klabauter") if isinstance(repos, dict) else None) or data.get("repos.agent_klabauter") or root
    return root if root and (Path(root) / "coordinator_core").is_dir() else None


def guard_answer(payload, guard, host):
    """The host guard's answer when it is a deny or an ask carrying a reason, else None (fall through to the door)."""
    guard = Path(guard)
    if not guard.is_file():
        guard = settings_home() / "unimatrix" / guard.name
    root = engine_root()
    if not (root and guard.is_file()):
        return None
    try:
        res = subprocess.run([sys.executable, str(guard), "--host", host, "--engine-root", root], input=payload,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        answer = json.loads(res.stdout)
    except (OSError, ValueError):
        return None
    if not isinstance(answer, dict) or res.returncode != 0:
        return None
    if answer.get("decision") == "deny" or (answer.get("decision") == "ask" and answer.get("reason")):
        return answer
    return None


VIBE_TO_CLAUDE_EVENT = {
    "session_start": "SessionStart",
    "pre_agent": "UserPromptSubmit",
    "pre_tool": "PreToolUse",
    "post_tool": "PostToolUse",
    "post_agent": "Stop",
}


def to_claude(raw):
    """(payload bytes for the door, True) when the payload is a vibe event, else (raw, False)."""
    try:
        p = json.loads(raw)
    except ValueError:
        return raw, False
    if not isinstance(p, dict):
        return raw, False
    name = VIBE_TO_CLAUDE_EVENT.get(str(p.get("hook_event_name") or ""))
    if name is None:
        return raw, False
    return json.dumps({**p, "hook_event_name": name}).encode("utf-8"), True


def to_vibe(rc, out, err):
    """The vibe structured response for a door answer: deny and ask deny with a reason, anything else allows.

    hook_specific_output.additional_context and system_message ride along when the door sent them:
    pre_agent/session_start read additional_context, and system_message is the hook's UI line.
    """
    try:
        v = json.loads(out) if out.strip() else {}
    except ValueError:
        v = {}
    v = dict(v) if isinstance(v, dict) else {}
    nested = v.get("hookSpecificOutput")
    if isinstance(nested, dict):
        v.update(nested)
    decision = str(v.get("permissionDecision") or v.get("decision") or "")
    reason = str(v.get("permissionDecisionReason") or v.get("reason") or "").strip()
    if decision in ("deny", "block") or (rc == 2 and not decision):
        return {"decision": "deny", "reason": reason or err.strip() or "denied by coordinator guard"}
    if decision in ("ask", "force_ask"):
        # Vibe cannot surface a hook ask: the reason is the denial (an ask is recoverable by hand).
        return {"decision": "deny", "reason": reason or "coordinator: confirm"}
    outv = {"decision": "allow"}
    ctx = v.get("hook_specific_output")
    if isinstance(ctx, dict) and isinstance(ctx.get("additional_context"), str):
        outv["hook_specific_output"] = {"additional_context": ctx["additional_context"]}
    if isinstance(v.get("system_message"), str) and v["system_message"]:
        outv["system_message"] = v["system_message"]
    return outv


def door_tries(rest):
    """Door launches in order: hook-run elsewhere; on Windows hook-run.exe, then hook-run.cmd via COMSPEC (Smart App Control installs only the .cmd)."""
    bin_dir = settings_home() / "bin"
    if os.name != "nt":
        return [[str(bin_dir / "hook-run"), *rest]]
    exe, cmd = bin_dir / "hook-run.exe", bin_dir / "hook-run.cmd"
    shell = os.environ.get("COMSPEC") or "cmd.exe"
    via_cmd = '"%s" /d /s /c "%s"' % (shell, subprocess.list2cmdline([str(cmd), *rest]))
    tries = [[str(exe), *rest], via_cmd]
    return tries if exe.is_file() or not cmd.is_file() else tries[::-1]


def main(argv):
    sep = argv.index("--") if "--" in argv else len(argv)
    own, tail = argv[:sep], argv[sep + 1:] if sep < len(argv) else []
    quiet = "--quiet" in own
    # --pass-2 (agy parity flag) is a no-op here: exit 2 is translated to a deny verdict below.
    guard = own[own.index("--host-guard") + 1] if "--host-guard" in own[:-1] else None
    host = own[own.index("--host") + 1] if "--host" in own[:-1] else "vibe"
    script = own[own.index("--script") + 1] if "--script" in own[:-1] else None
    skip = {"--quiet", "--pass-2"}
    if guard:
        skip |= {"--host-guard", guard, "--host", host}
    if script:
        skip |= {"--script", script}
    rest = [a for a in own if a not in skip] + tail
    tries = [[sys.executable, script]] if script else door_tries(rest)
    env = dict(os.environ, COORDINATOR_DOOR_STDIN_MODE="hook")
    try:
        payload = sys.stdin.buffer.read()
    except (OSError, ValueError):
        payload = b""
    if guard:
        answer = guard_answer(payload, guard, host)
        if answer is not None:
            if answer.get("decision") == "ask":
                answer = {"decision": "deny", "reason": answer.get("reason") or "coordinator: confirm"}
            sys.stdout.write(json.dumps(answer))
            return 0
    payload, vibe = to_claude(payload)
    extra = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE} if vibe else {}
    if not vibe:
        extra["stderr"] = subprocess.DEVNULL if quiet else None
    failed = []
    for attempt in tries:
        try:
            res = subprocess.run(
                attempt, env=env, input=payload, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), **extra,
            )
            break
        except OSError as exc:
            failed.append("%s: %s" % (attempt if isinstance(attempt, str) else attempt[0], exc))
    else:
        sys.stderr.write("vibe-hook-run: cannot run the door, tried %s\\n" % "; ".join(failed))
        return 127
    rc = res.returncode
    if not vibe:
        return rc
    out = res.stdout.decode("utf-8", "replace")
    err = res.stderr.decode("utf-8", "replace")
    if err and not quiet:
        sys.stderr.write(err)
    if rc not in (0, 2):
        sys.stdout.write(out)
        return rc
    sys.stdout.write(json.dumps(to_vibe(rc, out, err)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
'''


SHIM_REL = "hooks/agy-hook-run.py"
GUARD_REL = "unimatrix-host-guard.py"
SHIM_SOURCE = '''"""agy hook launcher: runs the settings-home hook-run door with stdin mode `hook`, shell-neutral.

argv: [--quiet] [--pass-2] [--server <name>]... [--host-guard <guard.py> --host agy] <hook-run args...>. --quiet drops the door's
stderr; --pass-2 maps its exit 2 to 0; --server allows a `call_mcp_tool` event for any other MCP server
without running the door; --host-guard first asks the host guard (shim, agy adapter, DIY nag)
and answers with its deny or reasoned ask, else falls through to the door.
An agy tool event (payload carries `toolCall`) is translated to the Claude shape for the door and the
door's verdict back to an explicit agy decision (agy fails closed on `{}`); any other payload passes whole.
"""
import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path


RESULT_KEYS = ("toolResult", "toolOutput", "toolResponse", "result", "output")
EM_ONLY_SCRIPTS = ("assert-em-role.py", "session-start-group-em-autoenter.py")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def settings_home():
    env, base = os.environ.get("COORDINATOR_SETTINGS_HOME"), Path.home()
    new, legacy = base / ".agent-coordinator-settings", base / ".coordinator-claude-settings"
    if env:
        stale = new.exists() and os.path.normcase(os.path.normpath(env)) == os.path.normcase(os.path.normpath(str(legacy)))
        return new if stale else Path(env)
    return legacy if legacy.exists() and not new.exists() else new


def _read_registry_text(path):
    """Registry text without blocking a concurrent replace; plain read only while no engine is importable."""
    try:
        from coordinator_core.shared_read import read_bytes_shared
    except ImportError:
        return path.read_text(encoding="utf-8")
    return read_bytes_shared(path).decode("utf-8")


def engine_root():
    """Published engine root: COORDINATOR_ENGINE_ROOT, else registry key repos.agent_klabauter; None on a miss."""
    env = os.environ.get("COORDINATOR_ENGINE_ROOT")
    if env and Path(env).is_dir():
        return env
    ml = Path(os.environ.get("MACHINE_LOCAL_REGISTRY_DIR") or settings_home() / "machine-local")
    root = None
    for name in ("registry.toml", "registry.local.toml"):
        try:
            data = tomllib.loads(_read_registry_text(ml / name))
        except (OSError, ValueError):
            continue
        repos = data.get("repos")
        root = (repos.get("agent_klabauter") if isinstance(repos, dict) else None) or data.get("repos.agent_klabauter") or root
    return root if root and (Path(root) / "coordinator_core").is_dir() else None


def guard_answer(payload, guard, host):
    """The host guard's answer when it is a deny or an ask carrying a reason, else None (fall through to the door)."""
    guard = Path(guard)
    if not guard.is_file():
        guard = settings_home() / "unimatrix" / guard.name
    root = engine_root()
    if not (root and guard.is_file()):
        return None
    try:
        res = subprocess.run([sys.executable, str(guard), "--host", host, "--engine-root", root], input=payload,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
        answer = json.loads(res.stdout)
    except (OSError, ValueError):
        return None
    if not isinstance(answer, dict) or res.returncode != 0:
        return None
    if answer.get("decision") == "deny" or (answer.get("decision") == "ask" and answer.get("reason")):
        return answer
    return None


def agy_event(p, event_arg=None):
    """The hook event of an agy payload: explicit --event, else its own name, else PostToolUse when it carries a tool result."""
    if event_arg:
        return str(event_arg)
    name = p.get("hookEventName") or p.get("hook_event_name")
    if name:
        return str(name)
    return "PostToolUse" if any(k in p for k in RESULT_KEYS) else "PreToolUse"


def classify_agy_session(p):
    """'em', 'agent', or None when session_role cannot classify `p`."""
    uni = settings_home() / "unimatrix"
    added = False
    if str(uni) not in sys.path:
        sys.path.insert(0, str(uni))
        added = True
    try:
        from _unimatrix import session_role
        ev = session_role.evidence_for("agy", p, os.environ)
        role = session_role.classify("agy", ev)
        if role == "em":
            return "em"
        if session_role._is_child(ev):
            return "agent"
        return None
    except Exception:
        return None
    finally:
        if added and str(uni) in sys.path:
            sys.path.remove(str(uni))


def to_claude(raw, event_arg=None):
    """(payload bytes for the door/script, True, parsed_dict, cwd) for an agy event, else (raw, False, None, None)."""
    try:
        p = json.loads(raw)
    except ValueError:
        return raw, False, None, None
    if not isinstance(p, dict):
        return raw, False, None, None
    call = p.get("toolCall") if isinstance(p.get("toolCall"), dict) else None
    if call is None and not event_arg:
        return raw, False, p, None
    ws = p.get("workspacePaths")
    cwd = str(ws[0]) if isinstance(ws, list) and ws else p.get("cwd") if isinstance(p.get("cwd"), str) else ""
    ev = agy_event(p, event_arg)
    out = {"hook_event_name": ev,
           "session_id": str(p.get("conversationId") or p.get("session_id") or "") or None,
           "cwd": cwd or None}
    if call is not None:
        args = call.get("args") if isinstance(call.get("args"), dict) else {}
        name = str(call.get("name") or "")
        if name in ("run_command", "manage_task"):
            name, args = "Bash", {"command": str(args.get("CommandLine") or args.get("Command") or "")}
        elif name == "call_mcp_tool":
            name = "mcp__%s__%s" % (args.get("ServerName") or "", args.get("ToolName") or "")
            args = args.get("Arguments") if isinstance(args.get("Arguments"), dict) else {}
        out["tool_name"] = name
        out["tool_input"] = args
        if ev == "PostToolUse":
            for k in RESULT_KEYS:
                if k in p:
                    out["tool_response"] = p[k]
                    break
    if ev == "Stop":
        out["stop_hook_active"] = bool(p.get("continuationActive") or p.get("stop_hook_active"))
    return json.dumps(out).encode("utf-8"), True, p, (cwd or None)


def to_agy(rc, out, err):
    """The agy decision object for a PreToolUse answer: deny and ask carry a reason, anything else is an explicit allow."""
    try:
        v = json.loads(out) if out.strip() else {}
    except ValueError:
        v = {}
    v = dict(v) if isinstance(v, dict) else {}
    nested = v.get("hookSpecificOutput")
    if isinstance(nested, dict):
        v.update(nested)
    decision = str(v.get("permissionDecision") or v.get("decision") or "")
    reason = str(v.get("permissionDecisionReason") or v.get("reason") or "").strip()
    if decision in ("deny", "block") or (rc == 2 and not decision):
        return {"decision": "deny", "reason": reason or err.strip() or "denied by coordinator guard"}
    if decision in ("ask", "force_ask"):
        return {"decision": decision, "reason": reason or "coordinator: confirm"}
    return {"decision": "allow"}


def extract_context(out):
    """Context/advisory text from a Claude hook stdout (JSON hookSpecificOutput/systemMessage, else stripped text)."""
    stripped = out.strip()
    if not stripped:
        return ""
    try:
        v = json.loads(stripped)
    except ValueError:
        return stripped
    if not isinstance(v, dict):
        return ""
    nested = v.get("hookSpecificOutput")
    add = nested.get("additionalContext") if isinstance(nested, dict) else None
    sys_msg = v.get("systemMessage")
    parts = [s.strip() for s in (add, sys_msg) if isinstance(s, str) and s.strip()]
    return "\\n\\n".join(parts)


def to_agy_lifecycle(ev, rc, out, err, raw_event, quiet):
    """(stdout_str, stderr_extra) for SessionStart, Stop, and PostToolUse under --event."""
    if ev == "PostToolUse":
        ctx = extract_context(out) if rc in (0, 2) else ""
        extra_err = (ctx + "\\n") if (ctx and not quiet) else ""
        return "{}", extra_err
    if rc not in (0, 2):
        return "{}", ""
    if ev == "SessionStart":
        ctx = extract_context(out)
        if not ctx:
            return "{}", ""
        return json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": ctx}}]}), ""
    if ev == "Stop":
        if isinstance(raw_event, dict) and (raw_event.get("continuationActive") or raw_event.get("stop_hook_active")):
            return "{}", ""
        try:
            v = json.loads(out) if out.strip() else {}
        except ValueError:
            v = {}
        v = dict(v) if isinstance(v, dict) else {}
        decision = str(v.get("decision") or v.get("permissionDecision") or "")
        reason = str(v.get("reason") or v.get("permissionDecisionReason") or "").strip()
        if decision in ("block", "deny") or (rc == 2 and not decision):
            return json.dumps({"decision": "continue", "reason": reason or err.strip() or "blocked by coordinator stop hook"}), ""
        return "{}", ""
    return json.dumps(to_agy(rc, out, err)), ""


def other_server(raw, servers):
    """The agy reply to send when a `call_mcp_tool` event targets a server outside `servers`, else None."""
    try:
        p = json.loads(raw)
    except ValueError:
        return None
    call = p.get("toolCall") if isinstance(p, dict) else None
    if not (isinstance(call, dict) and call.get("name") == "call_mcp_tool"):
        return None
    args = call.get("args") if isinstance(call.get("args"), dict) else {}
    if args.get("ServerName") in servers:
        return None
    return "{}" if agy_event(p) == "PostToolUse" else json.dumps({"decision": "allow"})


def door_tries(rest):
    """Door launches in order: hook-run elsewhere; on Windows hook-run.exe, then hook-run.cmd via COMSPEC (Smart App Control installs only the .cmd)."""
    bin_dir = settings_home() / "bin"
    if os.name != "nt":
        return [[str(bin_dir / "hook-run"), *rest]]
    exe, cmd = bin_dir / "hook-run.exe", bin_dir / "hook-run.cmd"
    shell = os.environ.get("COMSPEC") or "cmd.exe"
    via_cmd = '"%s" /d /s /c "%s"' % (shell, subprocess.list2cmdline([str(cmd), *rest]))
    tries = [[str(exe), *rest], via_cmd]
    return tries if exe.is_file() or not cmd.is_file() else tries[::-1]


def main(argv):
    sep = argv.index("--") if "--" in argv else len(argv)
    own, tail = argv[:sep], argv[sep + 1:] if sep < len(argv) else []
    quiet = "--quiet" in own
    pass_2 = "--pass-2" in own
    guard = own[own.index("--host-guard") + 1] if "--host-guard" in own[:-1] else None
    host = own[own.index("--host") + 1] if "--host" in own[:-1] else "agy"
    event_arg = own[own.index("--event") + 1] if "--event" in own[:-1] else None
    script = own[own.index("--script") + 1] if "--script" in own[:-1] else None
    servers = [own[i + 1] for i, a in enumerate(own[:-1]) if a == "--server"]
    skip = {"--quiet", "--pass-2"}
    drop = set()
    for flag in ("--host-guard", "--host", "--event", "--script", "--server"):
        drop |= {i + k for i, a in enumerate(own[:-1]) if a == flag for k in (0, 1)}
    rest = [a for i, a in enumerate(own) if a not in skip and i not in drop] + tail
    tries = [[sys.executable, script]] if script else door_tries(rest)
    env = dict(os.environ, COORDINATOR_DOOR_STDIN_MODE="hook")
    try:
        payload = sys.stdin.buffer.read()
    except (OSError, ValueError):
        payload = b""
    if servers:
        reply = other_server(payload, servers)
        if reply is not None:
            sys.stdout.write(reply)
            return 0
    if guard:
        answer = guard_answer(payload, guard, host)
        if answer is not None:
            sys.stdout.write(json.dumps(answer))
            return 0
    if script and Path(script).name in EM_ONLY_SCRIPTS and (event_arg or "SessionStart") == "SessionStart":
        try:
            raw_ev = json.loads(payload)
        except ValueError:
            raw_ev = {}
        role = classify_agy_session(raw_ev if isinstance(raw_ev, dict) else {})
        if role is None:
            sys.stderr.write("agy-hook-run: skipping %s — cannot classify session\\n" % Path(script).name)
            sys.stdout.write("{}")
            return 0
        if role != "em":
            sys.stdout.write("{}")
            return 0
    payload, agy, raw_event, run_cwd = to_claude(payload, event_arg)
    extra = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE} if agy else {}
    if not agy:
        extra["stderr"] = subprocess.DEVNULL if quiet else None
    if run_cwd and os.path.isdir(run_cwd):
        extra["cwd"] = run_cwd
    failed = []
    for attempt in tries:
        try:
            res = subprocess.run(
                attempt, env=env, input=payload, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), **extra,
            )
            break
        except OSError as exc:
            failed.append("%s: %s" % (attempt if isinstance(attempt, str) else attempt[0], exc))
    else:
        sys.stderr.write("agy-hook-run: cannot run the door, tried %s\\n" % "; ".join(failed))
        return 127
    rc = res.returncode
    if not agy:
        return 0 if pass_2 and rc == 2 else rc
    out = res.stdout.decode("utf-8", "replace")
    err = res.stderr.decode("utf-8", "replace")
    if err and not quiet:
        sys.stderr.write(err)
    ev = json.loads(payload)["hook_event_name"]
    if event_arg and ev != "PreToolUse":
        body, extra_err = to_agy_lifecycle(ev, rc, out, err, raw_event, quiet)
        if extra_err:
            sys.stderr.write(extra_err)
        sys.stdout.write(body)
        return 0 if (rc == 0 or (rc == 2 and (pass_2 or ev in ("Stop", "PostToolUse", "SessionStart")))) else rc
    if rc not in (0, 2):
        sys.stdout.write("{}" if event_arg else out)
        return rc
    if pass_2 and rc == 2:
        rc = 0
    sys.stdout.write("{}" if ev == "PostToolUse" else json.dumps(to_agy(rc, out, err)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
'''
DOOR_CMD_RE = re.compile(
    r'COORDINATOR_DOOR_STDIN_MODE=hook "\$\{COORDINATOR_SETTINGS_HOME:-[^}]*\}/bin/hook-run"'
    r"(?P<rest>(?: --advisory)? hooks\.\w+)(?P<quiet> 2>/dev/null)?"
    r"(?P<pass2>; rc=\$\?; \[ \$rc -eq 2 \] && rc=0; exit \$rc)?"
)
BASH_ONLY_RE = re.compile(r"^\s*[A-Za-z_]\w*=|rc=\$\?|/dev/null|\$\{\w+:-")


def _agy_python():
    """Interpreter name agy resolves on PATH: Windows has `python`, never a working `python3`."""
    return "python" if os.name == "nt" else "python3"


def _agy_hook_command(command, out_dir):
    """The shell-neutral launcher command for one Claude door hook command, else None.

    The shim path is baked absolute: agy on Windows hands `${PLUGIN_ROOT}` to python unexpanded and
    keeps literal quotes, so the path is quoted only when it holds a space.
    """
    m = DOOR_CMD_RE.fullmatch(command)
    if not m:
        return None
    flags = (" --quiet" if m["quiet"] else "") + (" --pass-2" if m["pass2"] else "")
    root = str(out_dir).replace(chr(92), "/").rstrip("/")
    if m["rest"].strip() == "hooks.preuse_bash_dispatch":
        flags += f" --host-guard {_quote_if_space(posixpath.dirname(root) + '/' + GUARD_REL)} --host agy"
    return f"{_agy_python()} {_quote_if_space(f'{root}/{SHIM_REL}')}{flags}{m['rest']}"


def _quote_if_space(path):
    return f'"{path}"' if " " in path else path


def _hook_run_args(handler):
    """Normalized `hook-run` argv for a `{"command": "hook-run", "args": [...]}` handler, else None."""
    if handler.get("command") != "hook-run":
        return None
    args = handler.get("args")
    if not (isinstance(args, list) and args and all(isinstance(a, str) for a in args)):
        return None
    cleaned = [a for a in args if a != "--stdin-hook"]
    if "--" in cleaned:
        sep = cleaned.index("--")
        if sep + 1 < len(cleaned) and cleaned[sep + 1] in ("python", "python3"):
            cleaned = [*cleaned[:sep + 1], _agy_python(), *cleaned[sep + 2:]]
    return cleaned


def _agy_hook_run_command(handler, out_dir, event=None):
    """The shim launcher for a native `hook-run` handler on Agy, else None."""
    door_args = _hook_run_args(handler)
    if not door_args:
        return None
    root = str(out_dir).replace(chr(92), "/").rstrip("/")
    out = f"{_agy_python()} {_quote_if_space(f'{root}/{SHIM_REL}')}"
    if event:
        out += f" --event {event}"
    if any(a == "hooks.preuse_bash_dispatch" for a in door_args):
        out += f" --host-guard {GUARD_REL} --host agy"
    if "--" in door_args:
        return out + " -- " + (_win_cmdline(door_args) if os.name == "nt" else shlex.join(door_args))
    flag_set = {"--quiet", "--pass-2", "--advisory"}
    flags = [a for a in door_args if a in flag_set]
    rest = [a for a in door_args if a not in flag_set]
    if not rest or not all(a.startswith("hooks.") for a in rest):
        return None
    for f in flags:
        out += f" {f}"
    return out + " " + " ".join(rest)


def _vibe_hook_run_command(handler, out_dir):
    """The shim launcher for a native `hook-run` handler on Vibe, else None."""
    door_args = _hook_run_args(handler)
    if not door_args:
        return None
    root = str(out_dir).replace(chr(92), "/").rstrip("/")
    out = f"{_agy_python()} {_quote_if_space(f'{root}/{VIBE_SHIM_REL}')}"
    if any(a == "hooks.preuse_bash_dispatch" for a in door_args):
        out += f" --host-guard {_quote_if_space(posixpath.dirname(root) + '/' + GUARD_REL)} --host vibe"
    if "--" in door_args:
        return out + " -- " + (_win_cmdline(door_args) if os.name == "nt" else shlex.join(door_args))
    flag_set = {"--quiet", "--pass-2", "--advisory"}
    flags = [a for a in door_args if a in flag_set]
    rest = [a for a in door_args if a not in flag_set]
    if not rest or not all(a.startswith("hooks.") for a in rest):
        return None
    for f in flags:
        out += f" {f}"
    return out + " " + " ".join(rest)


def _agy_door_launch_command(handler, out_dir, event=None):
    """The shim launcher for one `python3 + args` door_launch.py handler on Agy, else None."""
    args = handler.get("args")
    if not (isinstance(args, list) and all(isinstance(a, str) for a in args)):
        return None
    starts = [i for i, a in enumerate(args) if a.endswith(VIBE_DOOR_SCRIPT)]
    if not starts:
        return None
    door_args = args[starts[0] + 1:]
    if door_args and door_args[-1].endswith(VIBE_BOOT_SCRIPT):
        door_args = door_args[:-1]
    if not door_args:
        return None
    flag_set = {"--quiet", "--pass-2", "--advisory"}
    flags = [a for a in door_args if a in flag_set]
    rest = [a for a in door_args if a not in flag_set]
    if not rest or not all(a.startswith("hooks.") for a in rest):
        return None
    root = str(out_dir).replace(chr(92), "/").rstrip("/")
    out = f"{_agy_python()} {_quote_if_space(f'{root}/{SHIM_REL}')}"
    if event:
        out += f" --event {event}"
    for f in flags:
        out += f" {f}"
    if rest[0] == "hooks.preuse_bash_dispatch":
        out += f" --host-guard {GUARD_REL} --host agy"
    return out + " " + " ".join(rest)


def _agy_script_command(handler, out_dir, event=None):
    """The shim --script launcher for a bootstrap-style guard/dispatch handler on Agy, else None."""
    script = _vibe_bootstrap_script(handler)
    if script is None:
        return None
    root = str(out_dir).replace(chr(92), "/").rstrip("/")
    ev = f" --event {event}" if event else ""
    return f"{_agy_python()} {_quote_if_space(f'{root}/{SHIM_REL}')}{ev} --script {_quote_if_space(script)}"


def _vibe_matcher(matcher, event, plan):
    mapped = []
    for tok in matcher.split("|"):
        t = tok.strip()
        if t in plan.cfg["tools"]:
            mapped.append(plan.cfg["tools"][t])
            continue
        if TOOL_NAME_RE.fullmatch(t):
            plan.miss("matcher", "hooks/hooks.json", f"{event}: tool {t!r} has no vibe name")
        mapped.append(t)
    return "|".join(mapped)


def _vibe_hook_command(command, out_dir):
    """The shell-neutral vibe shim launcher for one Claude door hook command, else None.

    No --pass-2: the shim itself translates the door's exit 2 (ask) into a deny verdict and exits
    0, so Vibe's own fail-open/strict logic never sees a synthetic failure.
    """
    m = DOOR_CMD_RE.fullmatch(command)
    if not m:
        return None
    flags = " --quiet" if m["quiet"] else ""
    root = str(out_dir).replace(chr(92), "/").rstrip("/")
    if m["rest"].strip() == "hooks.preuse_bash_dispatch":
        flags += f" --host-guard {_quote_if_space(posixpath.dirname(root) + '/' + GUARD_REL)} --host vibe"
    return f"{_agy_python()} {_quote_if_space(f'{root}/{VIBE_SHIM_REL}')}{flags}{m['rest']}"


VIBE_DOOR_SCRIPT = "door_launch.py"
VIBE_BOOT_SCRIPT = "_hook_boot.py"


def _vibe_bootstrap_script(handler):
    """The guard/dispatch script a `python3 -c <bootstrap> <script> .../_hook_boot.py` handler runs, else None."""
    args = handler.get("args")
    if not (isinstance(args, list) and len(args) >= 4 and args[0] == "-c"):
        return None
    if not args[-1].endswith(VIBE_BOOT_SCRIPT):
        return None
    script = args[-2]
    return script if script.endswith(".py") else None


def _vibe_door_launch_command(handler, out_dir):
    """The shim launcher for one `python3 + args` door_launch.py handler, else None.

    The Claude tree routes hooks through `python3 -c <bootstrap> .../door_launch.py <flags> hooks.<op>
    .../_hook_boot.py`; the shim replaces door_launch wholesale — it carries the same op args to the
    hook-run door and translates the verdict, so the bootstrap and boot legs drop.
    """
    args = handler.get("args")
    if not (isinstance(args, list) and all(isinstance(a, str) for a in args)):
        return None
    starts = [i for i, a in enumerate(args) if a.endswith(VIBE_DOOR_SCRIPT)]
    if not starts:
        return None
    door_args = args[starts[0] + 1:]
    if door_args and door_args[-1].endswith(VIBE_BOOT_SCRIPT):
        door_args = door_args[:-1]
    if not door_args:
        return None
    flag_set = {"--quiet", "--pass-2", "--advisory"}
    flags = [a for a in door_args if a in flag_set]
    rest = [a for a in door_args if a not in flag_set]
    if not rest or not all(a.startswith("hooks.") for a in rest):
        return None
    root = str(out_dir).replace(chr(92), "/").rstrip("/")
    out = f"{_agy_python()} {_quote_if_space(f'{root}/{VIBE_SHIM_REL}')}"
    for f in flags:
        out += f" {f}"
    if rest[0] == "hooks.preuse_bash_dispatch":
        out += f" --host-guard {_quote_if_space(posixpath.dirname(root) + '/' + GUARD_REL)} --host vibe"
    return out + " " + " ".join(rest)


def _vibe_script_command(handler, out_dir):
    """The shim --script launcher for a bootstrap-style guard/dispatch handler, else None.

    A guard body prints Claude-shaped verdicts Vibe cannot parse (fail-open on deny, deny on allow
    under strict): the shim runs it and translates, so the verdict semantics survive the host.
    """
    script = _vibe_bootstrap_script(handler)
    if script is None:
        return None
    root = str(out_dir).replace(chr(92), "/").rstrip("/")
    return f"{_agy_python()} {_quote_if_space(f'{root}/{VIBE_SHIM_REL}')} --script {json.dumps(script)}"


def _toml_str(s):
    """One deterministic TOML basic string (backslash, quote and the three control escapes)."""
    out = s.replace("\\", "\\\\").replace('"', '\\"')
    for ch, esc in (("\t", "\\t"), ("\n", "\\n"), ("\r", "\\r")):
        out = out.replace(ch, esc)
    return f'"{out}"'


def _hooks_source(plugin_root):
    """The rows to translate: hooks.direct.json, whose launches a host can carry over, else hooks.json."""
    direct = plugin_root / "hooks" / "hooks.direct.json"
    return direct if direct.is_file() else plugin_root / "hooks" / "hooks.json"


def _hooks_vibe(plan, plugin_root) -> None:
    """Vibe branch: Claude hooks.json -> ai.mistral.vibe/hooks.toml [[hooks]] entries plus the strict shim.

    Vibe hooks are flat: each handler becomes one entry (name, type, command, match?, strict?).
    Tool-event handlers that are not shim launchers are dropped and reported — Vibe fail-opens on
    a foreign handler's reply, so keeping one would be a guard bypass. strict rides on the
    escalation-capable types when the map row requires it; Vibe forbids it on the rest.
    """
    src = _hooks_source(plugin_root)
    if not src.is_file():
        return
    try:
        data = json.loads(src.read_text(encoding="utf-8"))
    except ValueError as exc:
        plan.miss("hooks", "hooks/hooks.json", f"unparseable JSON: {exc}")
        return
    events = data.get("hooks") if isinstance(data, dict) else None
    if not isinstance(events, dict):
        plan.miss("hooks", "hooks/hooks.json", "no hooks object")
        return
    strict_required = bool(plan.cfg.get("hook_strict_required"))
    shim = False
    capped = False
    chunks: list[str] = []
    count = 0
    for event in sorted(events):
        if capped:
            break
        vibe_event = VIBE_EVENT_MAP.get(event)
        if vibe_event is None or vibe_event not in plan.cfg["hook_events"]:
            plan.miss("hook-event", "hooks/hooks.json", f"event {event!r} has no vibe equivalent")
            continue
        groups = events[event] if isinstance(events[event], list) else []
        for group in groups:
            matcher = None
            handlers = []
            if isinstance(group, dict) and isinstance(group.get("hooks"), list):
                if isinstance(group.get("matcher"), str):
                    matcher = _vibe_matcher(group["matcher"], event, plan)
                handlers = group["hooks"]
            else:
                handlers = [group]
            for h in handlers:
                if not isinstance(h, dict) or not isinstance(h.get("command"), str):
                    plan.miss("hook-command", "hooks/hooks.json", f"{event}: handler without a command dropped")
                    continue
                command = h["command"]
                neutral = _vibe_hook_command(command, plan.out_dir)
                if neutral is None and isinstance(h.get("args"), list):
                    neutral = _vibe_hook_run_command(h, plan.out_dir)
                if neutral is None and isinstance(h.get("args"), list):
                    neutral = _vibe_door_launch_command(h, plan.out_dir)
                if neutral is None and isinstance(h.get("args"), list):
                    neutral = _vibe_script_command(h, plan.out_dir)
                if neutral is None and isinstance(h.get("args"), list):
                    folded = _fold_args(command, h.get("args"))
                    if folded:
                        command = folded
                if neutral:
                    command = plan.rewrite(neutral).replace(plan.cfg["plugin_root_token"], plan.out_dir)
                    shim = True
                else:
                    # Vibe sets PLUGIN_ROOT as an env var but expands no token in a command string:
                    # bake the dest dir in, like the agy emitter does.
                    command = plan.rewrite(command).replace(plan.cfg["plugin_root_token"], plan.out_dir)
                    if vibe_event in plan.cfg["tool_hook_events"]:
                        plan.miss("hook-command", "hooks/hooks.json",
                                  f"{event}: command ...{command[-60:]!r} dropped; it bypasses the vibe adapter "
                                  "and the guard never sees the call")
                        continue
                if count == VIBE_MAX_HOOKS:
                    capped = True
                    plan.miss("hook-count", "hooks/hooks.json", f"over the {VIBE_MAX_HOOKS}-hook vibe cap; further handlers dropped")
                    break
                count += 1
                lines = ["[[hooks]]",
                         f"name = {_toml_str(f'coordinator-{vibe_event}-{count:02d}')}",
                         f"type = {_toml_str(vibe_event)}",
                         f"command = {_toml_str(command)}"]
                if matcher:
                    lines.append(f"match = {_toml_str(matcher)}")
                if strict_required and vibe_event in VIBE_STRICT_TYPES:
                    lines.append("strict = true")
                timeout = h.get("timeout")
                if isinstance(timeout, (int, float)) and not isinstance(timeout, bool):
                    lines.append(f"timeout = {timeout}")
                chunks.append("\n".join(lines) + "\n\n")
    if not chunks:
        return
    body = "".join(chunks).encode("utf-8")
    if len(body) > VIBE_MAX_HOOK_FILE_BYTES:
        plan.miss("hook-file", "hooks/hooks.json", f"{len(body)} bytes exceeds vibe's {VIBE_MAX_HOOK_FILE_BYTES}-byte hooks.toml cap")
        return
    plan.put(plan.cfg["hooks_path"], body, "hooks", "hooks/hooks.json")
    if shim:
        plan.put(VIBE_SHIM_REL, VIBE_SHIM_SOURCE.encode("utf-8"), "hooks", "hooks/hooks.json")


def _fold_args(command, args):
    """One command line for a single-token `command` with an `args` list, else None.

    agy runs only `command`; a bare `python3` would read the stdin payload as its program.
    """
    if not (isinstance(args, list) and args and all(isinstance(a, str) for a in args)):
        return None
    if not command or re.search(r"\s", command):
        return None
    exe = _agy_python() if command in ("python", "python3") else command
    return _win_cmdline([exe, *args]) if os.name == "nt" else shlex.join([exe, *args])


def _win_cmdline(argv):
    """argv joined by the MS C runtime quoting rules (the inverse of CommandLineToArgvW)."""
    def quote(a):
        if a and not re.search(r'[\s"]', a):
            return a
        a = re.sub(r'(\\*)"', lambda m: m[1] * 2 + '\\"', a)
        a = re.sub(r"(\\+)$", lambda m: m[1] * 2, a)
        return f'"{a}"'
    return " ".join(quote(a) for a in argv)


GATED_EVENT = "PreToolUse"


def _adapter_only(groups, adapted, plan) -> list:
    """PreToolUse groups cut to the handlers whose command is a shim launcher; agy fails closed on any other handler's reply, so the rest are reported and dropped."""
    kept = []
    for group in groups:
        handlers = group.get("hooks") if isinstance(group, dict) and isinstance(group.get("hooks"), list) else []
        live = [h for h in handlers if isinstance(h, dict) and h.get("command") in adapted]
        for h in handlers:
            if not (isinstance(h, dict) and h.get("command") in adapted):
                plan.miss("hook-command", "hooks/hooks.json",
                          f"{GATED_EVENT}: command ...{str(h.get('command') if isinstance(h, dict) else h)[-60:]!r} "
                          "dropped; it bypasses the agy adapter and agy fails closed on its reply")
        if live:
            kept.append({**group, "hooks": live})
    return kept


def _hooks(plan, plugin_root) -> None:
    if plan.cfg.get("hooks_format") == "toml":
        return _hooks_vibe(plan, plugin_root)
    src = _hooks_source(plugin_root)
    if not src.is_file():
        return
    try:
        data = json.loads(src.read_text(encoding="utf-8"))
    except ValueError as exc:
        plan.miss("hooks", "hooks/hooks.json", f"unparseable JSON: {exc}")
        return
    drop = set(plan.cfg["hook_drop_fields"])

    shim = []
    adapted = set()
    dropped_sentinel = object()

    def clean(o, event=None) -> object:
        if isinstance(o, dict):
            out = {k: clean(v, event) for k, v in o.items() if k not in drop}
            command = out.get("command")
            if isinstance(command, str):
                if isinstance(out.get("args"), list):
                    neutral = _agy_hook_run_command(out, plan.out_dir, event)
                    if neutral is None:
                        neutral = _agy_door_launch_command(out, plan.out_dir, event)
                    if neutral is None:
                        neutral = _agy_script_command(out, plan.out_dir, event)
                    if neutral:
                        out["command"] = neutral
                        out.pop("args", None)
                        out.pop("shell", None)
                        shim.append(True)
                        adapted.add(neutral)
                        return out
                    if event in plan.cfg["hook_events"]:
                        plan.miss("hook-command", "hooks/hooks.json",
                                  f"{event}: args handler {out.get('args')!r} dropped; neither launcher matched")
                    return dropped_sentinel
                neutral = _agy_hook_command(command, plan.out_dir)
                if neutral:
                    out["command"] = neutral
                    out.pop("shell", None)
                    shim.append(True)
                    adapted.add(neutral)
                elif BASH_ONLY_RE.search(command):
                    plan.miss("hook-command", "hooks/hooks.json", f"bash-only syntax in command {command[:60]!r}")
            return out
        if isinstance(o, list):
            return [v for v in (clean(x, event) for x in o) if v is not dropped_sentinel]
        # agy expands no ${PLUGIN_ROOT} in a hook arg on Windows: bake the dest dir into every string.
        return plan.rewrite(o).replace(plan.cfg["plugin_root_token"], plan.out_dir) if isinstance(o, str) else o

    if isinstance(data, dict) and isinstance(data.get("hooks"), dict):
        raw_hooks = data["hooks"]
        data = {k: v for k, v in data.items() if k not in drop and k != "hooks"}
        data["hooks"] = {ev: clean(groups, ev) for ev, groups in raw_hooks.items()}
    else:
        data = clean(data)
    events = data.get("hooks") if isinstance(data, dict) else None
    if isinstance(events, dict):
        for event in sorted(events):
            if event not in plan.cfg["hook_events"]:
                plan.miss("hook-event", "hooks/hooks.json", f"event {event!r} has no agy equivalent")
                del events[event]
                continue
            groups = events[event] if isinstance(events[event], list) else []
            if event not in plan.cfg["tool_hook_events"]:
                flat = _flatten_groups(groups, event, plan)
                if not flat:
                    del events[event]
                else:
                    events[event] = flat
                continue
            if event == GATED_EVENT:
                groups = events[event] = _adapter_only(groups, adapted, plan)
                if not groups:
                    del events[event]
                    continue
            else:
                groups = events[event] = [
                    g for g in groups
                    if not (isinstance(g, dict) and "hooks" in g and isinstance(g["hooks"], list) and not g["hooks"])
                ]
                if not groups:
                    del events[event]
                    continue
            for group in groups:
                if isinstance(group, dict) and isinstance(group.get("matcher"), str):
                    servers = _matcher_servers(group["matcher"])
                    group["matcher"] = _hook_matcher(group["matcher"], event, plan)
                    for h in group.get("hooks") if servers and isinstance(group.get("hooks"), list) else ():
                        if isinstance(h, dict) and h.get("command") in adapted:
                            h["command"] += "".join(f" --server {_quote_if_space(s)}" for s in servers)
    named = {_hook_name(event): {event: events[event]} for event in sorted(events)} if isinstance(events, dict) else {}
    plan.put(plan.cfg["hooks_path"], _json_bytes(named), "hooks", "hooks/hooks.json")
    if shim:
        plan.put(SHIM_REL, SHIM_SOURCE.encode("utf-8"), "hooks", "hooks/hooks.json")


AGY_TOOL_SURFACE_MAPPING = """## Agy Tool & Surface Mapping

Coordinator skills and agents are authored against Claude Code tool names; use the corresponding Agy native tools and routes:

- `Read` -> `read_file`
- `Write` -> `write_file`
- `Edit` / `MultiEdit` -> `edit_file`
- `Bash` / `PowerShell` -> `run_command` (`manage_task` for background tasks)
- `Glob` / `Grep` -> `read_file` for a known path, else `run_command` with `rg` / `git grep`
- `Agent` -> `invoke_subagent`
- `AskUserQuestion` -> `ask_question`
- `SendMessage` -> `send_message` to your parent; `unimatrix-send.py` (`--to <peer> "<msg>"`) for a peer session
- `WebSearch` / `WebFetch` -> `search_web`
- `ToolSearch` / `mcp__<server>__<tool>` -> `call_mcp_tool` (`ServerName`, `ToolName`, `Arguments`); `list_resources` / `read_resource` for MCP resources
- `Workflow` -> write `.coordinator-local/em-submit.json` and run `coordinator-invoke engine_ask.submit` + `workflow.fire_wait`
"""


TOOL_SURFACE_SKILL = "agy-tool-surface-mapping"
TOOL_SURFACE_SKILL_DESCRIPTION = "Map Claude Code tool names (Read, Bash, Agent, Workflow, ...) to Agy native tools"
TOOL_SURFACE_POINTER = f"Skills and agents use Claude Code tool names; read the `{TOOL_SURFACE_SKILL}` skill for the Agy equivalents.\n"


def _rules(plan, plugin_root) -> None:
    found = _doctrine_source(plugin_root)
    source = found[1] if found else f"global-doctrine/{DOCTRINE_NAMES[0]}"
    if plan.cfg.get("rules_tool_surface"):
        head = [f"trigger: {plan.cfg['rules_trigger']}"]
        skill_head = [f"name: {TOOL_SURFACE_SKILL}", f"description: {TOOL_SURFACE_SKILL_DESCRIPTION}"]
        skill = _join_frontmatter(skill_head, AGY_TOOL_SURFACE_MAPPING).encode("utf-8")
        data = _join_frontmatter(head, TOOL_SURFACE_POINTER).encode("utf-8")
        cap = plan.cfg["max_text_bytes"]
        if len(skill) > cap:
            plan.miss("oversize", source, f"{len(skill)} bytes exceeds the {cap}-byte cap")
            return
        plan.put(f"skills/{TOOL_SURFACE_SKILL}/SKILL.md", skill, "skill", source)
        plan.put(plan.cfg["rules_path"], data, "rules", source)
        return
    text = _doctrine_text(plugin_root)
    if text is None:
        plan.miss("rules", source, "no global-doctrine/AGENTS.md (or legacy CLAUDE.md) beside the plugin root")
        return
    head, body = _split_frontmatter(plan.rewrite(text))
    if getattr(plan, "host", None) == "vibe":
        # rules_path is AGENTS.md: Vibe loads it as plain instructions, no frontmatter, no trigger key.
        data = _lf(body).encode("utf-8")
        cap = plan.cfg["max_text_bytes"]
        if len(data) > cap:
            plan.miss("oversize", source, f"{len(data)} bytes exceeds the {cap}-byte cap")
            return
        plan.put(plan.cfg["rules_path"], data, "rules", source)
        return
    head = list(head or [])
    i, _ = _field(head, "trigger")
    line = f"trigger: {plan.cfg['rules_trigger']}"
    if i is None:
        head.insert(0, line)
    else:
        head[i] = line
    data = _join_frontmatter(head, body).encode("utf-8")
    cap = plan.cfg["max_text_bytes"]
    if len(data) > cap:
        plan.miss("oversize", source, f"{len(data)} bytes exceeds the {cap}-byte cap")
        return
    plan.put(plan.cfg["rules_path"], data, "rules", source)


def _manifest(plan, plugin_root) -> None:
    """plugin.json at the output root: name, version, description, logo from the source manifest."""
    src = plugin_root / plan.cfg["source_manifest_path"]
    source = {}
    if src.is_file():
        try:
            loaded = json.loads(src.read_text(encoding="utf-8"))
            source = loaded if isinstance(loaded, dict) else {}
        except ValueError as exc:
            plan.miss("manifest", plan.cfg["source_manifest_path"], f"unparseable JSON: {exc}")
    else:
        plan.miss("manifest", plan.cfg["source_manifest_path"], "no source plugin manifest; name taken from the directory")
    manifest = {"name": source.get("name") or plugin_root.resolve().name}
    for key in ("version", "description"):
        if isinstance(source.get(key), str):
            manifest[key] = source[key]
    logo = source.get("logo")
    if isinstance(logo, str) and logo:
        manifest["logo"] = logo
        logo_path = plugin_root / logo
        if not Path(logo).is_absolute() and ".." not in Path(logo).parts and logo_path.is_file():
            plan.put_file(Path(logo).as_posix(), logo_path, "file", logo)
    if getattr(plan, "host", None) == "vibe":
        # The ai.mistral.vibe extension gates Vibe's native components (hooks included); without
        # it the generated hooks.toml would never load.
        manifest["extensions"] = {"ai.mistral.vibe": {"schemaVersion": 1}}
    plan.put(plan.cfg["manifest_path"], _json_bytes(manifest), "manifest", plan.cfg["source_manifest_path"])


def _copied_dirs(plan, plugin_root) -> None:
    for name in plan.cfg["copy_dirs"]:
        d = plugin_root / name
        if not d.is_dir():
            continue
        for rel, p in _walk(d):
            if name == "hooks" and rel == "hooks.json":
                continue
            plan.put_file(f"{name}/{rel}", p, "file", f"{name}/{rel}")


def _unhandled_top_level(plan, plugin_root) -> None:
    handled = {"agents", "commands", "skills", "hooks", *plan.cfg["copy_dirs"], *plan.cfg["ignore_top_level"]}
    for child in sorted(plugin_root.iterdir(), key=lambda c: c.name):
        if child.name not in handled and child.name not in SKIP_NAMES:
            plan.miss("surface", child.name, "no mapping for this plugin surface")


def _resident_catalog(plan, plugin_root) -> None:
    if plan.host == "agy":
        plan.core_names = resident_core_names(plugin_root / "skills")
    _command_skills(plan, plugin_root)
    _skills(plan, plugin_root)
    if plan.core_names is not None:
        validate_core_sources(plugin_root / "skills", plan.core_names, plan.core_sources)


def validate_agy_core(plugin_root) -> None:
    """Check the Agy source selection using its actual translation without publishing any files."""
    cfg = load_table()["agy"]
    plan = _Plan(cfg, cfg.get("token_suffixes", ()))
    plan.host = "agy"
    _resident_catalog(plan, Path(plugin_root))


def _prepare_out(out_dir, plugin_root):
    out, src = out_dir.resolve(), plugin_root.resolve()
    if out == src or src.is_relative_to(out) or out.is_relative_to(src):
        raise ValueError(f"out dir {out_dir} overlaps the plugin source {plugin_root}")
    if out.exists():
        if not out.is_dir():
            raise ValueError(f"out path {out_dir} is not a directory")
        entries = sorted(out.iterdir(), key=lambda c: c.name)
        if entries and not (out / UNMAPPED_NAME).is_file():
            raise ValueError(f"out dir {out_dir} is not empty and holds no prior {UNMAPPED_NAME}; refusing to clear it")
        for e in entries:
            if e.is_dir() and not e.is_symlink():
                shutil.rmtree(e)
            else:
                e.unlink()
    out.mkdir(parents=True, exist_ok=True)
    return out


def generate(plugin_root, out_dir, host: str = "agy") -> dict:
    """Write `host`'s plugin tree for `plugin_root` into `out_dir`.

    Returns {"written": [sorted posix rel paths, UNMAPPED.json included],
    "unmapped": [{"kind", "source", "reason"}, ...] sorted}. ValueError for an unknown host or an
    out_dir that is non-empty without a prior UNMAPPED.json (or overlaps the source); the tree is
    built in memory first, so a failed run clears nothing.
    """
    plugin_root, out_dir = Path(plugin_root), Path(out_dir)
    table = load_table()
    if host not in table:
        raise ValueError(f"unknown host {host!r}; table has {', '.join(sorted(table))}")
    cfg = table[host]
    if not plugin_root.is_dir():
        raise ValueError(f"plugin root {plugin_root} is not a directory")
    plan = _Plan(cfg, cfg.get("token_suffixes", ()))
    plan.host = host
    plan.out_dir = out_dir.resolve().as_posix()
    if not cfg.get("manifest_path"):
        for kind, source in _inventory(plugin_root):
            plan.miss(kind, source, NO_MAP)
    else:
        _manifest(plan, plugin_root)
        _agents(plan, plugin_root)
        _resident_catalog(plan, plugin_root)
        _hooks(plan, plugin_root)
        _rules(plan, plugin_root)
        _copied_dirs(plan, plugin_root)
        _unhandled_top_level(plan, plugin_root)
    unmapped = [{"kind": k, "source": s, "reason": r} for k, s, r in sorted(plan.unmapped)]
    plan.files[UNMAPPED_NAME] = _json_bytes({"host": host, "unmapped": unmapped})
    out = _prepare_out(out_dir, plugin_root)
    written = sorted(plan.files)
    for rel in written:
        target = out.joinpath(*rel.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(plan.files[rel])
    return {"written": written, "unmapped": unmapped}


def main(argv: list[str]) -> int:
    """Library module: only `--help` is answered; anything else exits 2 with nothing to run."""
    if any(a in ("-h", "--help") for a in argv):
        print("usage: unimatrix-plugin-gen [-h]\ntranslate a coordinator plugin tree into a host-plugin tree (library module)")
        return 0
    print("unimatrix-plugin-gen: library module; nothing to run", file=__import__("sys").stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(__import__("sys").argv[1:]))
