"""Halt record contract: validate a typed halt against disk and the registries; `commentary` never satisfies a field."""
from __future__ import annotations

import re
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, NamedTuple, Optional

from coordinator_core.ops.dispatch_emit.halt_remedy_class import HALT_REMEDY

BLOCKER_KINDS = ("test_id", "refusal_code", "missing_plan_row", "gate_id", "run_id")
TRIGGER_KINDS = ("run_lands", "run_released", "nodes_green", "gate_clears")
ROUTE_PM = "pm"
ROUTE_OWNER = "owner"

_SHA = re.compile(r"[0-9a-f]{40}")
_LOCATOR_LINE = re.compile(r"^(?P<path>.+?):(?P<line>[1-9][0-9]*)$")
_SOURCE_READ_MAX = 2_000_000


class Verdict(NamedTuple):
    """`ok` only when `missing` is empty; a non-ok halt is undiagnosed and counts against the budget. `route` is `pm` for a dead owner."""

    ok: bool
    missing: tuple
    undiagnosed: bool
    route: str


def halt_classes() -> tuple:
    """The closed set of halt classes: the keys of `halt_remedy_class.HALT_REMEDY`."""
    return tuple(HALT_REMEDY)


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _repo_path(root: Path, rel: str) -> Optional[Path]:
    norm = rel.replace("\\", "/")
    pure = PurePosixPath(norm)
    if not norm or pure.is_absolute() or ".." in pure.parts or re.match(r"^[A-Za-z]:", norm):
        return None
    return Path(root) / pure


def _read_bounded(path: Path) -> Optional[str]:
    try:
        with path.open("rb") as fh:
            return fh.read(_SOURCE_READ_MAX).decode("utf-8", "replace")
    except OSError:
        return None


def _node_id_resolves(root: Path, ref: str) -> bool:
    """`path::name` (optionally `path::Class::name[param]`): the file exists and defines the final name."""
    path_part, sep, tail = ref.partition("::")
    if not sep or not tail:
        return False
    target = _repo_path(root, path_part)
    if target is None or not target.is_file():
        return False
    name = tail.split("::")[-1].split("[", 1)[0]
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        return False
    text = _read_bounded(target)
    return text is not None and re.search(rf"^\s*(?:async\s+)?(?:def|class)\s+{re.escape(name)}\b", text, re.M) is not None


def _run_id_resolves(root: Path, ref: str) -> bool:
    """A run the registry knows: a token record is live or its record directory exists."""
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        if run_token.is_live(root, ref):
            return True
        return record_dir(root, ref).is_dir()
    except (ValueError, OSError):
        return False


def _registry_codes() -> frozenset:
    from coordinator_core import deny_registry as dr

    codes: set = set()
    for table in ("OP_REFUSAL_CLASS", "LANDING_REFUSAL_CLASS", "PERCOLATE_REFUSAL_CLASS"):
        codes.update(getattr(dr, table, {}))
    return frozenset(codes)


def _registry_gates() -> frozenset:
    from coordinator_core import deny_registry as dr

    gates: set = set()
    for table in ("GUARD_DENY_CLASS", "SUBAGENT_DENY_CLASS"):
        gates.update(getattr(dr, table, {}))
    return frozenset(gates)


def _plan_row_resolves(root: Path, ref: str) -> bool:
    """`<plan path>#<row id>`: the plan file exists on disk and the row id is a plain token."""
    plan, sep, row = ref.partition("#")
    target = _repo_path(root, plan)
    return bool(sep) and target is not None and target.is_file() and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", row) is not None


def _blocker_resolves(root: Path, blocker: Any) -> Optional[str]:
    """None when the blocker resolves; else the reason."""
    if not isinstance(blocker, Mapping):
        return "blocker is not an object"
    kind, ref = blocker.get("kind"), blocker.get("ref")
    if kind not in BLOCKER_KINDS:
        return f"blocker.kind must be one of {BLOCKER_KINDS}"
    if not _text(ref):
        return "blocker.ref is empty"
    if kind == "test_id":
        ok = _node_id_resolves(root, ref)
    elif kind == "run_id":
        ok = _run_id_resolves(root, ref)
    elif kind == "refusal_code":
        ok = ref in _registry_codes()
    elif kind == "gate_id":
        ok = ref in _registry_gates()
    else:
        ok = _plan_row_resolves(root, ref)
    return None if ok else f"blocker {kind} {ref!r} does not resolve"


def _evidence_resolves(root: Path, evidence: Any) -> Optional[str]:
    if not isinstance(evidence, Mapping):
        return "evidence is not an object"
    sha, locator = evidence.get("sha"), evidence.get("locator")
    if not (isinstance(sha, str) and _SHA.fullmatch(sha)):
        return "evidence.sha is not a 40-hex sha"
    if not _text(locator):
        return "evidence.locator is empty"
    if "::" in locator:
        return None if _node_id_resolves(root, locator) else f"evidence.locator node id {locator!r} does not resolve"
    match = _LOCATOR_LINE.match(locator)
    path_part, line = (match["path"], int(match["line"])) if match else (locator, 0)
    target = _repo_path(root, path_part)
    if target is None or not target.is_file():
        return f"evidence.locator {locator!r} is not a file on disk"
    if line:
        text = _read_bounded(target)
        if text is None or line > text.count("\n") + 1:
            return f"evidence.locator {locator!r} line is past the file end"
    return None


def _trigger_resolves(root: Path, trigger: Any) -> Optional[str]:
    if not isinstance(trigger, Mapping):
        return "resume_trigger is not an object"
    kind, ref = trigger.get("kind"), trigger.get("ref")
    if kind not in TRIGGER_KINDS:
        return f"resume_trigger.kind must be one of {TRIGGER_KINDS}"
    if not _text(ref):
        return "resume_trigger.ref is empty"
    if kind in ("run_lands", "run_released"):
        ok = _run_id_resolves(root, ref)
    elif kind == "nodes_green":
        ok = _node_id_resolves(root, ref)
    else:
        ok = ref in _registry_gates()
    return None if ok else f"resume_trigger {kind} {ref!r} does not resolve"


def _reproduction_problem(reproduction: Any) -> Optional[str]:
    if not (isinstance(reproduction, (list, tuple)) and reproduction):
        return "reproduction is not a non-empty argv list"
    if not all(_text(a) for a in reproduction):
        return "reproduction argv carries an empty or non-string element"
    return None


def _owner_live(root: Path, owner: Any) -> bool:
    if not _text(owner):
        return False
    from coordinator_core.session import liveness

    try:
        return bool(liveness.session_live(owner, str(root)))
    except Exception:
        return False


def validate(root: Path, record: Mapping) -> Verdict:
    """Check every contract field against disk and the registries; `commentary` never fills a field. A dead or absent owner routes to the PM."""
    root = Path(root)
    missing = tuple(problems(root, record))
    route = ROUTE_OWNER if isinstance(record, Mapping) and _owner_live(root, record.get("owner_session")) else ROUTE_PM
    return Verdict(not missing, missing, bool(missing), route)


def problems(root: Path, record: Mapping) -> dict:
    """Field name -> the reason it fails, for a refusal message; empty when `validate` is ok."""
    root = Path(root)
    if not isinstance(record, Mapping):
        return {"record": "record is not an object"}
    found = {
        "blocker": _blocker_resolves(root, record.get("blocker")),
        "evidence": _evidence_resolves(root, record.get("evidence")),
        "reproduction": _reproduction_problem(record.get("reproduction")),
        "resume_trigger": _trigger_resolves(root, record.get("resume_trigger")),
    }
    if record.get("halt_class") not in HALT_REMEDY:
        found["halt_class"] = "halt_class is outside halt_remedy_class.HALT_REMEDY"
    if not _text(record.get("clearing_action")):
        found["clearing_action"] = "clearing_action is empty"
    if not _text(record.get("owner_session")):
        found["owner_session"] = "owner_session is empty"
    count = record.get("halt_count")
    if count is not None and not (isinstance(count, int) and not isinstance(count, bool) and count >= 1):
        found["halt_count"] = "halt_count is not a positive int"
    return {k: v for k, v in found.items() if v}
