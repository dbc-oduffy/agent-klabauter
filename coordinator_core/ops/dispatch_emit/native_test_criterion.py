"""coordinator_core.ops.dispatch_emit.native_test_criterion -- prep's answer to "does this plan's C++
have a runnable test or an owed native criterion?".

INVARIANT: the answer comes from the stage's own functions (`_declared_pytest_targets`, `_test_scope`,
`_is_cpp_target`, `em_owed_test_criterion`), so prep and the stage cannot disagree on what counts.

TRAP: a non-C++ plan must never import `ask_stage`; the suffix tuple below is a local copy for that
cheap exit, pinned equal to `ask_stage._CPP_SUFFIXES` by a test.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Any, List, Mapping, Optional, Sequence

_CPP_SUFFIXES = (".cpp", ".h", ".hpp", ".inl")

_ROW_SHAPE = (
    "{id: <id>, title: <title>, change_kind: verification, surface: <C++ file>, writes: [], "
    "performer: em, disposition: open, test_criterion: {kind: ue-automation, tests: [<exact test name>]}, "
    "body: <how the EM runs them>}"
)


def _is_cpp_path(path: Any) -> bool:
    return isinstance(path, str) and path.replace("\\", "/").lower().endswith(_CPP_SUFFIXES)


def native_test_gap(
    plan_path: Path,
    plan_text: str,
    raw_rows: Sequence[Any],
    root: Path,
    sizing: Optional[Mapping],
) -> Optional[str]:
    """None when the plan needs no native test row, else the finding detail.

    A plan needs none when no open row writes C++, when a runnable (non-C++) test target is declared,
    or when an em-performed `ue-automation` row names tests (or was discharged with evidence).
    Unreadable spines return None: SPINE reports them.
    """
    if not any(
        _is_cpp_path(p)
        for raw in raw_rows or ()
        if isinstance(raw, dict) and isinstance(raw.get("writes"), list)
        for p in raw["writes"]
    ):
        return None
    from coordinator_core.ops.dispatch_emit.ask_stage import (
        _declared_pytest_targets,
        _is_cpp_target,
        _test_scope,
    )
    from coordinator_core.ops.dispatch_emit.em_test_criterion import (
        EM_DISCHARGED_KIND,
        em_owed_test_criterion,
    )
    from coordinator_core.ops.dispatch_emit.pathspec import DirectoryShapedWriteError, _declared_paths
    from coordinator_core.ops.dispatch_emit.spine_read import SpineReadError, read_spine
    from coordinator_core.ops.dispatch_emit.wave_map import build_waves
    from coordinator_core.ops.plan_tasks_mutate import read_em_discharges

    try:
        waves = build_waves(read_spine(plan_path, plan_text=plan_text))
        written: List[str] = []
        for wave in waves:
            for row in wave:
                written.extend(_declared_paths(row))
        cpp = [p for p in dict.fromkeys(written) if _is_cpp_path(p)]
        if not cpp:
            return None
        targets = _declared_pytest_targets(plan_text, root, sizing=sizing) or _test_scope(waves, root)[0]
    except (SpineReadError, DirectoryShapedWriteError):
        return None
    if any(not _is_cpp_target(t) for t in targets):
        return None
    owed = em_owed_test_criterion(list(raw_rows), written, read_em_discharges(plan_path))
    if owed and (owed.get("kind") == EM_DISCHARGED_KIND or any(str(t).strip() for t in owed.get("tests") or ())):
        return None
    names = ", ".join(cpp[:3]) + (f" (+{len(cpp) - 3} more)" if len(cpp) > 3 else "")
    head = f"writes C++ ({names}) and names no test the engine can run; the run would halt tests_not_run"
    if any(PurePosixPath(p.replace("\\", "/")).suffix.lower() == ".py" for p in written):
        return f"{head}. The plan also writes Python, so an EM row cannot stand in: name a pytest target in `## Test surface`."
    if owed:
        return f"{head}. The em-performed ue-automation row {owed.get('row')} names no tests: fill `test_criterion.tests` with exact names."
    return (
        f"{head}. Add an EM row declaring the native tests by exact name: {_ROW_SHAPE}; "
        "or name a `ue:<uproject>::<filter>` or pytest target in `## Test surface` "
        "(C++ outside Unreal has only the pytest route)."
    )
