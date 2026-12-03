"""Recognise the coordinator's own services among the settings-home cutover's holders.

Pure functions, no spawns. A service is ours when its launch definition (a launchd plist, a
systemd user unit or a scheduled task naming the old home) belongs to the Unimatrix, example-retrieval-repo
or coordinator fleet families, or when a pinned process descends (ppid chain) from a process that
a recognised definition launched. Everything else stays foreign and remains a RESTART.
"""

from __future__ import annotations

import dataclasses
import plistlib
import re
import shlex
from pathlib import Path
from typing import Any, Optional

_FAMILIES = {
    "unimatrix": (
        re.compile(r"unimatrix", re.I),
        re.compile(
            r"unimatrix[-_][\w\-]*\.(?:py|cmd|ps1|sh|exe)\b|unimatrix[-_]|[/\\]unimatrix[/\\]ctl[/\\]", re.I
        ),
    ),
    "project-rag": (
        re.compile(r"project[-_]rag", re.I),
        re.compile(r"project[-_]rag|run_daemon_supervisor", re.I),
    ),
    "coordinator-fleet": (
        re.compile(r"com\.coordinator\.(?:pruner|hostsampler)|Coordinator(?:Pruner|HostSampler)", re.I),
        re.compile(r"host[-_]?sampler|pruner", re.I),
    ),
}
_SCRIPT = re.compile(r"[\w.\-]+\.(?:py|sh|ps1|cmd|exe)\b")
_GENERIC_SCRIPT = re.compile(r"^(?:python|pythonw|pwsh|powershell|cmd|sh|bash|zsh)[\d.]*\.(?:exe|sh|cmd)$", re.I)


@dataclasses.dataclass(frozen=True)
class OwnedService:
    """One restartable service of the coordinator's own.

    `kind` is launchd, systemd, schtask (a launch definition) or process (a pid that descends from
    a definition). `launch_definition` is the definition's file path or task name; a process-kind
    service restarts only through it, never from its captured `argv`. `pids` are the live holder
    pids the service accounts for.
    """

    kind: str
    label: str
    argv: tuple
    launch_definition: str
    pids: tuple = ()


@dataclasses.dataclass
class _Definition:
    service: OwnedService
    holder: Any
    families: frozenset
    scripts: frozenset
    pids: list = dataclasses.field(default_factory=list)


def _read_text(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError:
        return b""


def _scripts_in(text: str) -> frozenset:
    return frozenset(s for s in _SCRIPT.findall(text) if not _GENERIC_SCRIPT.match(s))


def _families_in(text: str) -> frozenset:
    return frozenset(k for k, (loose, _strict) in _FAMILIES.items() if loose.search(text))


def _plist_argv(raw: bytes) -> tuple:
    try:
        args = plistlib.loads(raw).get("ProgramArguments") or []
    except Exception:
        return ()
    return tuple(str(a) for a in args)


def _unit_argv(text: str) -> tuple:
    for line in text.splitlines():
        if line.startswith("ExecStart="):
            try:
                return tuple(shlex.split(line[len("ExecStart="):]))
            except ValueError:
                return ()
    return ()


def _definition_for(ctx: Any, holder: Any) -> Optional[_Definition]:
    if holder.kind == "file":
        path = Path(holder.data.get("path", ""))
        fkind = holder.data.get("fkind")
        raw = _read_text(path)
        text = raw.decode("utf-8", "replace")
        if ctx.platform == "darwin" and fkind == "plist" and path.parent.name == "LaunchAgents":
            kind, argv = "launchd", _plist_argv(raw)
            label = ""
            try:
                label = plistlib.loads(raw).get("Label") or ""
            except Exception:
                pass
            label = label or path.stem
        elif ctx.platform.startswith("linux") and path.suffix in (".service", ".timer") and path.parent.name == "user":
            kind, argv, label = "systemd", _unit_argv(text), path.name
        else:
            return None
        families = _families_in(f"{label}\n{path.name}\n{text}")
        if not families:
            return None
        return _Definition(
            OwnedService(kind, label, argv, str(path)), holder, families, _scripts_in(text)
        )
    if holder.kind == "task":
        name = str(holder.data.get("task") or holder.where)
        families = _families_in(name)
        if not families:
            return None
        return _Definition(OwnedService("schtask", name, (), name), holder, families, frozenset())
    return None


def _head(holder: Any) -> str:
    return str(holder.data.get("argv") or holder.data.get("head") or "")


def _owns_process(definition: _Definition, head: str) -> bool:
    if definition.scripts and definition.scripts & _scripts_in(head):
        return True
    return any(_FAMILIES[f][1].search(head) for f in definition.families)


def recognise_owned(ctx: Any, holders: list) -> tuple:
    """Split `holders` into (owned_services, foreign_holders).

    owned_services lists each recognised launch definition and one process-kind service per owned
    pid, all naming their definition. foreign_holders is every holder not consumed by a service,
    in input order. A pinned process is owned only when its command line matches a recognised
    definition, or its recorded `ppid` chain reaches an owned pid; a pid with no recorded `ppid`
    and no definition match is foreign.
    """
    definitions = [d for d in (_definition_for(ctx, h) for h in holders) if d is not None]
    procs = {
        h.data["pid"]: h for h in holders
        if h.kind == "process" and h.data.get("pinned") and isinstance(h.data.get("pid"), int)
    }
    owner: dict = {}
    for pid, h in procs.items():
        head = _head(h)
        for d in definitions:
            if _owns_process(d, head):
                owner[pid] = d
                break
    changed = True
    while changed:
        changed = False
        for pid, h in procs.items():
            if pid in owner:
                continue
            ppid = h.data.get("ppid")
            if isinstance(ppid, int) and ppid != pid and ppid in owner:
                owner[pid] = owner[ppid]
                changed = True

    services: list = []
    consumed: set = set()
    for d in definitions:
        d.pids = sorted(p for p, o in owner.items() if o is d)
        consumed.add(id(d.holder))
        services.append(dataclasses.replace(d.service, pids=tuple(d.pids)))
        for pid in d.pids:
            head = _head(procs[pid])
            consumed.add(id(procs[pid]))
            services.append(OwnedService(
                "process", f"pid {pid}", tuple(head.split()), d.service.launch_definition, (pid,)
            ))
    foreign = [h for h in holders if id(h) not in consumed]
    return services, foreign
