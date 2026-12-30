"""Put edits the recorder could not attribute back into the journal of the run whose workflow made them.

A write made while several runs of one session were live is logged as an ``own-edit-miss`` (path and agent, no
text) to every candidate run. The agent's own transcript still holds the text and whether the call succeeded, and
its workflow names the run. ``shell_writes`` reads the same transcripts for writes made from the shell, which no
hook journals: it names files and journals nothing. Spawns no process.
"""
from __future__ import annotations

import ast
import json
import os
import re
import shlex
from collections import Counter
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple


def _missed_agents(root: Path, run_id: str, paths: Sequence[str]) -> Dict[str, float]:
    """``{agent id: first miss time}`` of unattributed writes to ``paths`` logged to this run or a recent one."""
    agents: Dict[str, float] = {}
    for found in missed_writers(root, run_id, paths, unattributed_only=True).values():
        for agent, at in found.items():
            agents[agent] = min(at, agents.get(agent, at))
    return agents


def missed_writers(
    root: Path, run_id: str, paths: Sequence[str], *, unattributed_only: bool = False
) -> Dict[str, Dict[str, float]]:
    """``{path: {agent id: first miss time}}`` of own-edit-miss rows for ``paths`` logged to this run or a recent
    one; ``unattributed_only`` leaves out the in-place shell-edit rows."""
    from coordinator_core.git import call_io_scope
    from coordinator_core.ops.dispatch_emit import stranded_sibling
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, record_dir
    from coordinator_core.write_guards.record_run_own_edit import MISS_FILE

    base = Path(root) / RECORD_DIR_ROOT
    recent = call_io_scope.memo(
        "review-prep-peer-dirs", f"{base}\0{run_id}", lambda: stranded_sibling.recent_run_dirs(base, run_id)
    )
    wanted = set(paths)
    writers: Dict[str, Dict[str, float]] = {}
    for rdir in [record_dir(root, run_id), *(d for _name, d in recent)]:
        raw = call_io_scope.read_bytes(rdir / MISS_FILE)
        for line in (raw or b"").splitlines():
            if unattributed_only and b"unattributed" not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or row.get("path") not in wanted:
                continue
            agent, at = row.get("agent_id"), row.get("at")
            if isinstance(agent, str) and isinstance(at, (int, float)):
                agents = writers.setdefault(row["path"], {})
                agents[agent] = min(at, agents.get(agent, at))
    return writers


def _transcript_edits(root: Path, transcript: Path, paths: Sequence[str]) -> List[Tuple[str, str, str, str, bool]]:
    """``(path, kind, old, new, replace_all)`` of each Write/Edit/MultiEdit of ``paths`` that succeeded, in order."""
    from coordinator_core.write_guards.record_run_own_edit import MATCHERS, _fragments, _relative

    wanted = set(paths)
    calls: Dict[str, tuple] = {}
    landed: set = set()
    with open(transcript, "rb") as handle:
        for line in handle:
            if b'"tool_use' not in line and b'"tool_result' not in line:
                continue
            try:
                content = (json.loads(line).get("message") or {}).get("content")
            except (ValueError, AttributeError):
                continue
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use" and block.get("name") in MATCHERS:
                    given = block.get("input")
                    rel = _relative(root, str(given.get("file_path") or "")) if isinstance(given, dict) else None
                    if rel in wanted:
                        calls[str(block.get("id"))] = (rel, block["name"], given)
                elif block.get("type") == "tool_result" and not block.get("is_error"):
                    landed.add(str(block.get("tool_use_id")))
    return [
        (rel, *piece) for call, (rel, tool, given) in calls.items() if call in landed for piece in _fragments(tool, given)
    ]


def recover(root: Path, run_id: str, paths: Sequence[str]) -> Dict[str, int]:
    """Journal the missed edits of ``paths`` under the run each agent worked for; ``{run id: lines added}``.

    Looks only at agents of the sessions owning ``run_id``. An agent whose workflow names no single run, or with no
    transcript, adds nothing. Lines a journal already holds are not added again. Never raises."""
    from coordinator_core.git import call_io_scope
    from coordinator_core.ops.dispatch_emit import own_edit_journal as journal, run_write_prints
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage, record_dir
    from coordinator_core.ops.dispatch_emit.resume_gate import _owners

    added: Counter = Counter()
    try:
        agents = _missed_agents(root, run_id, paths)
        sessions = sorted(_owners(read_run_stage(root, run_id) or {})) if agents else []
        for agent in sorted(agents, key=lambda a: (agents[a], a)):
            found: Optional[Tuple[str, Path]] = next(
                (hit for sid in sessions if (hit := run_write_prints.workflow_owner(root, sid, agent))), None
            )
            if found is None:
                continue
            owner, transcript = found
            directory = record_dir(root, owner)
            held = Counter(
                (path, e["kind"], e["old"], e["new"], bool(e.get("replace_all")))
                for path, rows in journal.entries(directory).items()
                for e in rows
                if e.get("agent_id") == agent
            )
            for edit in _transcript_edits(root, transcript, paths):
                if held[edit] > 0:
                    held[edit] -= 1
                    continue
                path, kind, old, new, replace_all = edit
                journal.append(directory, path, kind, old, new, replace_all, run_id=owner, agent_id=agent)
                call_io_scope.invalidate(path=journal.journal_path(directory))
                call_io_scope.invalidate("own-hunk-journal")
                added[owner] += 1
    except Exception:  # noqa: BLE001 -- recovery adds evidence; without it attribution refuses as before
        pass
    return dict(added)


_HEREDOC_RE = re.compile(r"(?<!<)<<(?!<)-?[ \t]*(['\"]?)([A-Za-z_]\w*)\1")
_INTERPRETER_RE = re.compile(r"(?:^|[;&|(\s/])(?:python[\d.]*|node|ruby|perl)(?:\s|$)")
_SHELL_RE = re.compile(r"(?:^|[;&|(\s/])(?:bash|sh|zsh)(?:\s|$)")
_CODE_WRITES_RE = re.compile(
    r"""\.write|write_(?:text|bytes)|writeFile|appendFile|\bopen\([^)\n]*['"][rbt]*[wax+]|shutil\.|fileinput|inplace"""
    r"""|os\.(?:replace|rename|remove|unlink)|\.(?:rename|unlink)\("""
)
_CD_RE = re.compile(r"""(?:^|[;&|(\n])[ \t]*cd[ \t]+("[^"\n]*"|'[^'\n]*'|[^\s;&|)]+)""")


def _heredocs(command: str) -> Tuple[str, List[Tuple[str, str]]]:
    """``(shell text without heredoc bodies, [(opening line, body)])``."""
    shell: List[str] = []
    docs: List[Tuple[str, str]] = []
    lines = iter(command.split("\n"))
    for line in lines:
        shell.append(line)
        for _quote, end in _HEREDOC_RE.findall(line):
            body: List[str] = []
            for inner in lines:
                if inner.strip() == end:
                    break
                body.append(inner)
            docs.append((line, "\n".join(body)))
    return "\n".join(shell), docs


_PYTHON_STDIN_RE = re.compile(  # the heredoc is the program only with no script file, -c or -m
    r"(?:^|[;&|(\s/])python[\d.]*(?:[ \t]+-[BEIOPSqsu]+)*(?:[ \t]+-(?![\w-])(?P<args>[^<|;&>]*))?[ \t]*<<-?[ \t]*['\"]"
)
_INERT_MODULES = frozenset({"ast", "collections", "datetime", "difflib", "glob", "hashlib", "itertools", "json",
                            "math", "os", "pathlib", "re", "sys", "textwrap", "yaml"})
_INERT_OS = frozenset({"environ", "getcwd", "getenv", "listdir", "path", "sep", "stat", "walk"})
_EXPANDS_RE = re.compile(r"[$`*?\[{]|^~")


def _shell_value(word: str, shell: str) -> Optional[str]:
    """``word`` with a ``$VAR`` expanded from the command's one literal assignment of it; None when the shell
    could expand it any further."""
    found = re.fullmatch(r"\$\{?(\w+)\}?", word)
    if not found:
        return None if _EXPANDS_RE.search(word) else word
    values = re.findall(
        rf"""(?:^|[;&\n])[ \t]*(?:export[ \t]+)?{found[1]}=("[^"\n]*"|'[^'\n]*'|[^\s;&|]*)""", shell
    )
    value = values[0].strip("\"'") if len(values) == 1 else "$"
    return None if _EXPANDS_RE.search(value) else value


def _script_targets(opening: str, body: str, shell: str) -> Optional[List[str]]:
    """Every file the quoted-heredoc Python script ``body`` writes, or None when any write cannot be followed."""
    launch = _PYTHON_STDIN_RE.search(opening)
    if launch is None:
        return None
    try:
        tree = ast.parse(body)
        argv = ["-", *(_shell_value(w, shell) for w in shlex.split(launch["args"] or ""))]
    except (SyntaxError, ValueError):
        return None
    nodes = list(ast.walk(tree))
    stores = Counter(n.id for n in nodes if isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load))
    stores.update(n.arg for n in nodes if isinstance(n, ast.arg))
    bound: Dict[str, "ast.expr"] = {}
    for n in nodes:
        if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
            bound[n.targets[0].id] = n.value
        elif isinstance(n, ast.withitem) and isinstance(n.optional_vars, ast.Name):
            bound[n.optional_vars.id] = n.context_expr

    def value(node: object, depth: int = 0) -> Optional[str]:
        if depth > 4:
            return None
        if isinstance(node, ast.Constant):
            return node.value if isinstance(node.value, str) else None
        if isinstance(node, ast.Name):
            return value(bound.get(node.id), depth + 1) if stores[node.id] == 1 else None
        if isinstance(node, ast.Subscript) and ast.unparse(node.value) == "sys.argv":
            index = node.slice.value if isinstance(node.slice, ast.Constant) else None
            return argv[index] if isinstance(index, int) and 0 <= index < len(argv) else None
        if isinstance(node, ast.Call) and ast.unparse(node.func) in ("Path", "pathlib.Path") and len(node.args) == 1:
            return value(node.args[0], depth + 1)
        return None

    def is_open(node: object) -> bool:
        if not isinstance(node, ast.Call):
            return False
        func = node.func
        return (isinstance(func, ast.Name) and func.id == "open") or (
            isinstance(func, ast.Attribute) and func.attr == "open"
        )

    called = {id(n.func) for n in nodes if isinstance(n, ast.Call)}
    targets: List[str] = []
    for n in nodes:
        if isinstance(n, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in n.names] if isinstance(n, ast.Import) else [n.module or ""]
            if any(m.split(".")[0] not in _INERT_MODULES for m in names):
                return None
            if any(m.split(".")[0] == "os" for m in names) and (
                isinstance(n, ast.ImportFrom) or any(a.asname for a in n.names)
            ):
                return None
        elif isinstance(n, ast.Name):
            if n.id in ("exec", "eval", "compile", "getattr", "__import__") or n.id == "open" and id(n) not in called:
                return None
        elif isinstance(n, ast.Attribute):
            if isinstance(n.value, ast.Name) and n.value.id == "os" and n.attr not in _INERT_OS:
                return None
            if n.attr in ("open", "write", "writelines", "write_text", "write_bytes") and id(n) not in called:
                return None
            if n.attr in ("rename", "unlink", "rmdir", "touch", "symlink_to", "hardlink_to"):
                return None
        elif isinstance(n, ast.Call):
            func = n.func
            attr = func.attr if isinstance(func, ast.Attribute) else ""
            if attr == "replace" and len(n.args) < 2:
                return None
            target: Optional["ast.expr"] = None
            if is_open(n):
                plain = isinstance(func, ast.Name)
                position = 1 if plain else 0
                mode = next((k.value for k in n.keywords if k.arg == "mode"), None)
                mode = mode or (n.args[position] if len(n.args) > position else None)
                text = "r" if mode is None else value(mode)
                if text is not None and not set(text) & set("wax+"):
                    continue
                target = (n.args[0] if n.args else next((k.value for k in n.keywords if k.arg == "file"), None)) \
                    if plain else func.value
            elif attr in ("write_text", "write_bytes"):
                target = func.value
            elif attr in ("write", "writelines"):
                receiver = func.value
                if isinstance(receiver, ast.Name) and stores[receiver.id] == 1:
                    receiver = bound.get(receiver.id)
                if is_open(receiver) or (receiver is not None and ast.unparse(receiver) in ("sys.stdout", "sys.stderr")):
                    continue
                return None
            else:
                continue
            path = value(target)
            if path is None:
                return None
            targets.append(os.path.normpath(path).replace("\\", "/"))
    return targets


def _named(rel: str, root: Path, cwds: Sequence[str]) -> "re.Pattern[str]":
    """Matches ``rel`` as written from the root or from any of ``cwds``."""
    target = os.path.join(str(root), rel)
    names = {rel, target, target.replace("\\", "/")}
    for cwd in cwds:
        try:
            names.add(os.path.relpath(target, cwd).replace("\\", "/"))
        except ValueError:  # Windows: cwd is on another drive
            continue
    alternatives = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
    return re.compile(rf"(?<![\w./-])(?:\./)?(?:{alternatives})(?![\w/-])(?!\.\w)")


def _writes(command: str, name: "re.Pattern[str]") -> bool:
    """True when ``command`` may have written a file ``name`` matches. A plain read does not."""
    from coordinator_core.write_guards.record_run_own_edit import inplace_edit_paths

    shell, docs = _heredocs(command)
    if any(name.search(p) for p in inplace_edit_paths(shell)):
        return True
    for target in re.findall(r"""(?<![<>=-])>{1,2}\|?[ \t]*("[^"\n]*"|'[^'\n]*'|[^\s;&|<>()]+)""", shell):
        if name.search(target.strip("\"'")):
            return True
    for segment in re.split(r"[;&|\n]+", shell):
        words = [w.strip("\"'") for w in segment.split()]
        if not words:
            continue
        program = os.path.basename(words[0])
        rest = words[1:]
        if program in ("tee", "rm", "mv", "truncate", "patch") and any(name.search(w) for w in rest):
            return True
        if program in ("cp", "install") and rest and name.search(rest[-1]):
            return True
        if program == "git" and rest[:1] and rest[0] in ("apply", "checkout", "restore") and name.search(segment):
            return True
    mentioned = bool(name.search(command))
    for opening, body in docs:
        if _INTERPRETER_RE.search(opening):
            if mentioned and _CODE_WRITES_RE.search(body):
                targets = _script_targets(opening, body, shell)
                if targets is None or any(name.search(t) for t in targets):
                    return True
        elif _SHELL_RE.search(opening) and _writes(body, name):
            return True
        elif re.search(r"\b(?:git[ \t]+apply|patch)\b", opening) and name.search(body):
            return True
    return mentioned and bool(_INTERPRETER_RE.search(shell)) and bool(re.search(r"[ \t]-[ce]\b", shell)) and bool(
        _CODE_WRITES_RE.search(shell)
    )


def _shell_calls(transcript: Path) -> List[Tuple[str, str]]:
    """``(command, cwd)`` of each Bash call in ``transcript``."""
    calls: List[Tuple[str, str]] = []
    with open(transcript, "rb") as handle:
        for line in handle:
            if b'"tool_use"' not in line or b'"Bash"' not in line:
                continue
            try:
                row = json.loads(line)
                content = (row.get("message") or {}).get("content")
            except (ValueError, AttributeError):
                continue
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") == "Bash":
                    command = (block.get("input") or {}).get("command")
                    if isinstance(command, str):
                        calls.append((command, str(row.get("cwd") or "")))
    return calls


def shell_writes(root: Path, run_id: str, paths: Sequence[str]) -> Set[str]:
    """The ``paths`` a shell command of one of the run's agents (row executor or fix leg) may have written.

    The agents are those bound to the run's lineage or logged as a miss for it; only their transcripts are read.
    Naming a path claims no hunk of it. Never raises."""
    from coordinator_core.ops.dispatch_emit import own_hunk_candidate, run_write_prints
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage, record_dir
    from coordinator_core.ops.dispatch_emit.resume_gate import _owners

    found: Set[str] = set()
    try:
        lineage = sorted(own_hunk_candidate._lineage_ids(root, run_id))
        agents: Set[str] = set(_missed_agents(root, run_id, paths))
        sessions: Set[str] = set()
        for member in lineage:
            agents |= run_write_prints._bound_agents(root, member)
            sessions |= _owners(read_run_stage(root, member) or {})
    except Exception:  # noqa: BLE001 -- no run record to read names nothing
        return found
    for agent in sorted(agents):
        try:
            hit = next(
                (h for sid in sorted(sessions) if (h := run_write_prints.workflow_owner(root, sid, agent, lineage))),
                None,
            )
            if hit is None or (hit[0] not in lineage and agent not in run_write_prints._bound_agents(root, run_id)):
                continue
            for command, cwd in _shell_calls(hit[1]):
                # Every spelling `_named` matches ends in the file's name; parsing a command without it costs seconds.
                named = [p for p in paths if p not in found and p.rpartition("/")[2] in command]
                if not named:
                    continue
                cwds = [cwd or str(root)]
                for target in _CD_RE.findall(command):
                    cwds.append(os.path.normpath(os.path.join(cwds[-1], os.path.expanduser(target.strip("\"'")))))
                found.update(p for p in named if _writes(command, _named(p, root, cwds)))
        except Exception:  # noqa: BLE001 -- one unreadable transcript names nothing
            continue
    return found
