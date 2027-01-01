"""Why a Verify-leg test is red: per-test failure detail, the leg's environment against the host's, and whether
the red reproduces outside the leg. Imported by ``clean_overlay_verify``; must not import it."""

from __future__ import annotations

import functools
import json
import os
import re
import shutil
import subprocess
import sys
from importlib import metadata
from typing import Collection, Mapping, Optional, Sequence

from coordinator_core.win_portability import no_console_creationflags

_TAIL_LINES = 40
_TAIL_CHARS = 4000
_PLUGIN_GROUP = "pytest11"
_PLUGIN_TIMEOUT_S = 10

_HEADER_RE = re.compile(r"^_+ (?!_)(.*[^_ ]) _+$")
_SECTION_STOP_RE = re.compile(r"^(?:={3,} .* ={3,}|-+ Captured .* -+)$")
_FRAME_RE = re.compile(r"^(?!E\s|>|\s)(.+?):\d+:(?: |$)")
_LOCATOR_RE = re.compile(r"^(?!E\s|>|\s).+?:\d+: ([A-Za-z_][\w.]*)$")
_E_CLASS_RE = re.compile(r"^E\s+(?:[A-Za-z_]\w*\.)*([A-Z]\w*|error|timeout):(?:\s|$)")
_E_ASSERT_RE = re.compile(r"^E\s+assert\b")
_E_LINE_RE = re.compile(r"^E(?:\s|$)")
_HEADER_KINDS = ("", "ERROR at setup of ", "ERROR at teardown of ", "ERROR collecting ")

_COMPLETED_RE = re.compile(
    r"^(?=.* in \d+(?:\.\d+)?s\b).*?\b[1-9]\d* (?:passed|failed|xpassed|xfailed)\b", re.MULTILINE,
)
_COLLECTION_ERROR_RE = re.compile(r"ERROR collecting |errors? during collection")


def _slashed(path: str) -> str:
    return path.replace("\\", "/")


def _sections(output: str) -> list:
    """``(kind, name, body_lines)`` per pytest failure or error section, in output order."""
    found: list = []
    body: Optional[list] = None
    for line in output.splitlines():
        head = _HEADER_RE.match(line)
        if head:
            title = head.group(1)
            kind = next(k for k in _HEADER_KINDS[1:] + ("",) if title.startswith(k))
            body = []
            found.append((kind, _slashed(title[len(kind):]), body))
        elif _SECTION_STOP_RE.match(line):
            body = None
        elif body is not None:
            body.append(line)
    return found


def _keys_of(node_id: str) -> tuple:
    """``(file, title)`` a node id's section is printed under."""
    path, sep, rest = node_id.partition("::")
    path = _slashed(path)
    if not sep:
        return path, path
    name, bracket, params = rest.partition("[")
    return path, name.replace("::", ".") + bracket + params


def _names_file(body: Sequence[str], path: str) -> bool:
    for line in body:
        frame = _FRAME_RE.match(line)
        if frame:
            seen = _slashed(frame.group(1))
            if seen == path or seen.endswith("/" + path):
                return True
    return False


def _assign_sections(output: str, ids: Sequence[str]) -> dict:
    """``{node_id: body_lines}``. Ids whose file a same-named section names take it first; the rest consume
    the remaining same-named sections in order."""
    sections = _sections(output)
    used: set = set()
    chosen: dict = {}
    for by_file in (True, False):
        for node_id in ids:
            if node_id in chosen:
                continue
            path, title = _keys_of(node_id)
            for kind in _HEADER_KINDS:
                hit = next((
                    i for i, (k, name, body) in enumerate(sections)
                    if i not in used and k == kind and name == title and (not by_file or _names_file(body, path))
                ), None)
                if hit is not None:
                    used.add(hit)
                    chosen[node_id] = sections[hit][2]
                    break
    return chosen


def _exception_type(body: Sequence[str]) -> str:
    for pattern in (_LOCATOR_RE, _E_CLASS_RE):
        found = [m.group(1) for m in map(pattern.match, body) if m]
        if found:
            return found[-1].rsplit(".", 1)[-1]
    return "AssertionError" if any(_E_ASSERT_RE.match(line) for line in body) else ""


def _section_tail(body: Sequence[str]) -> str:
    """The first ``E`` lines (the raise message leads) followed by the last locator, within both caps."""
    locator = [line for line in body if _LOCATOR_RE.match(line)][-1:]
    errors = [line for line in body if _E_LINE_RE.match(line)][:_TAIL_LINES - len(locator)]
    if not locator:
        return "\n".join(errors)[:_TAIL_CHARS]
    last = locator[0][:_TAIL_CHARS]
    head = "\n".join(errors)[:max(_TAIL_CHARS - len(last) - 1, 0)]
    return f"{head}\n{last}" if head else last


def _summary_of(output: str, node_id: str) -> str:
    for line in output.splitlines():
        for prefix in ("FAILED ", "ERROR "):
            entry = line[len(prefix):] if line.startswith(prefix) else None
            if entry is not None and (entry == node_id or entry.startswith(node_id + " - ")):
                return line[:_TAIL_CHARS]
    return ""


def red_details(output: str, ids: Sequence[str]) -> tuple:
    """One ``{node_id, exception_type, tail}`` per id of ``ids``, in order, read from pytest ``output``. An id
    with no section has ``exception_type`` ``""`` and its short-summary line as ``tail``."""
    chosen = _assign_sections(output, ids)
    details = []
    for node_id in ids:
        body = chosen.get(node_id)
        details.append({
            "node_id": node_id,
            "exception_type": "" if body is None else _exception_type(body),
            "tail": _summary_of(output, node_id) if body is None else _section_tail(body),
        })
    return tuple(details)


def _env_key(key: str) -> str:
    return key.upper() if sys.platform == "win32" else key


def env_delta(leg: Mapping[str, str], host: Mapping[str, str]) -> dict:
    """Sorted key names ``added``, ``removed`` and ``changed`` in ``leg`` against ``host``. Names only, so no
    secret value reaches a written file."""
    mine = {_env_key(k): (k, v) for k, v in leg.items()}
    theirs = {_env_key(k): (k, v) for k, v in host.items()}
    return {
        "added": sorted(mine[k][0] for k in mine.keys() - theirs.keys()),
        "removed": sorted(theirs[k][0] for k in theirs.keys() - mine.keys()),
        "changed": sorted(mine[k][0] for k in mine.keys() & theirs.keys() if mine[k][1] != theirs[k][1]),
    }


def _resolved(python: str) -> str:
    """``python`` as a comparable path. A link is followed only within its own directory: a venv's
    ``python`` links out to the base install and is a different interpreter from it."""
    path = os.path.abspath(shutil.which(python) or python)
    seen: set = set()
    while os.path.islink(path) and path not in seen:
        seen.add(path)
        target = os.path.normpath(os.path.join(os.path.dirname(path), os.readlink(path)))
        if os.path.dirname(target) != os.path.dirname(path):
            break
        path = target
    head, name = os.path.split(path)
    return os.path.normcase(os.path.join(os.path.realpath(head), name))


@functools.lru_cache(maxsize=None)
def _spawned_plugins(python: str) -> Optional[tuple]:
    code = (
        "import json\nfrom importlib import metadata\n"
        f"print(json.dumps(sorted({{e.name for e in metadata.entry_points(group={_PLUGIN_GROUP!r})}})))"
    )
    try:
        done = subprocess.run(
            [python, "-c", code], capture_output=True, text=True, errors="replace",
            stdin=subprocess.DEVNULL, timeout=_PLUGIN_TIMEOUT_S, **no_console_creationflags(),
        )
        if done.returncode != 0:
            return None
        return tuple(json.loads(done.stdout.strip().splitlines()[-1]))
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None


def plugins_of(python: str) -> Optional[tuple]:
    """Sorted ``pytest11`` entry-point names installed for ``python``; ``None`` when unreadable."""
    resolved = _resolved(python)
    if resolved != _resolved(sys.executable):
        return _spawned_plugins(resolved)
    try:
        return tuple(sorted({e.name for e in metadata.entry_points(group=_PLUGIN_GROUP)}))
    except Exception:  # noqa: BLE001 - a broken distribution must not cost the verdict
        return None


def leg_env(
    interpreter: str, cwd: str, basetemp: str, env: Mapping[str, str], host: Mapping[str, str],
    plugins: Optional[Sequence[str]], expected: Collection[str],
) -> dict:
    """The record of one leg launch. ``expected`` in the result is the delta keys that are in ``expected``."""
    delta = env_delta(env, host)
    wanted = {_env_key(k) for k in expected}
    return {
        "interpreter": str(interpreter),
        "cwd": str(cwd),
        "basetemp": str(basetemp),
        "env_delta": delta,
        "plugins": None if plugins is None else list(plugins),
        "expected": sorted(k for keys in delta.values() for k in keys if _env_key(k) in wanted),
    }


def env_mismatch(leg: Mapping, host_interpreter: str, host_plugins: Optional[Sequence[str]]) -> tuple:
    """One line per unexpected difference between a ``leg_env`` record and the host. cwd and basetemp are
    recorded in the record but are never a mismatch."""
    lines = []
    if _resolved(leg["interpreter"]) != _resolved(host_interpreter):
        lines.append(f"interpreter: leg={leg['interpreter']} host={host_interpreter}")
    mine = leg["plugins"]
    if mine is None or host_plugins is None:
        lines.append("plugins: unreadable")
    elif set(mine) != set(host_plugins):
        leg_only = ",".join(sorted(set(mine) - set(host_plugins)))
        host_only = ",".join(sorted(set(host_plugins) - set(mine)))
        lines.append(f"plugins: leg-only={leg_only} host-only={host_only}")
    expected = {_env_key(k) for k in leg["expected"]}
    for kind in ("added", "removed", "changed"):
        lines.extend(f"env {k}: {kind}" for k in leg["env_delta"][kind] if _env_key(k) not in expected)
    return tuple(lines)


def failed_again(rerun_failing: Sequence[str], ids: Sequence[str]) -> list:
    """The ``ids`` that ``rerun_failing`` names, by node id or by file."""
    failed = {_slashed(f) for f in rerun_failing}
    return [i for i in ids if _slashed(i) in failed or _slashed(i.split("::", 1)[0]) in failed]


def classify_red(returncode: int, output: str, rerun_failing: Sequence[str], ids: Sequence[str]) -> str:
    """``environment_divergent``, ``product`` or ``unclassified`` from a rerun of the red ``ids`` outside the
    leg's environment."""
    again = bool(failed_again(rerun_failing, ids))
    completed = bool(_COMPLETED_RE.search(output))
    if returncode == 1 and again:
        return "product"
    if returncode in (0, 1):
        # trap: `python -m pytest` also exits 1 when pytest cannot be imported; only a completed test counts.
        return "environment_divergent" if completed else "unclassified"
    if returncode == 2 and again and _COLLECTION_ERROR_RE.search(output):
        return "product"
    return "unclassified"
