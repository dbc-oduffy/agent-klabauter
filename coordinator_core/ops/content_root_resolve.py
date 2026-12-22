"""coordinator_core.ops.content_root_resolve — in-process plugin content-root
resolution for the NotebookLM preflight.

The shell shim (`resolve-coordinator-clone.cmd`) can exit 0 with empty stdout
under an agent shell, which leaves the preflight with `plugin_root=unresolved`.
`resolve_plugin_content_root` never shells out: it walks the same ladder in
process, then falls back to the clone root and finally to this engine's own
checkout. It is a plain function plus a `python -m` entry that always prints a
newline-terminated path, and registers the warm op `install.content_root_resolve`.

Consumer: the deep-research `nlm-preflight` stage, which calls the op through
coordinator-invoke in place of the shim (the prompt-template edit is DoE-owned).
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from coordinator_core._content_root_primitive import content_root_for
from coordinator_core.ipc import register_op


def _from_content_ladder() -> Optional[str]:
    from coordinator_core.resolve_coordinator_clone import (
        ResolveCoordinatorCloneError,
        resolve_content_root,
    )

    try:
        return resolve_content_root()
    except ResolveCoordinatorCloneError:
        return None


def _from_clone_root() -> Optional[str]:
    from coordinator_core.resolve_coordinator_clone import (
        ResolveCoordinatorCloneError,
        resolve_clone_root,
    )

    try:
        clone = resolve_clone_root()
    except ResolveCoordinatorCloneError:
        return None
    found = content_root_for(clone)
    return str(found) if found is not None else None


def _from_engine_checkout() -> Optional[str]:
    found = content_root_for(Path(__file__).resolve().parents[2])
    return str(found) if found is not None else None


_RUNGS: Tuple[Tuple[str, Callable[[], Optional[str]]], ...] = (
    ("content-ladder", _from_content_ladder),
    ("clone-root", _from_clone_root),
    ("engine-checkout", _from_engine_checkout),
)


def resolve_plugin_content_root() -> Tuple[Optional[str], str]:
    """Return `(path, rung)` for the first rung yielding an existing directory,
    or `(None, "unresolved")`. A rung that raises or returns a non-directory
    is skipped, never fatal."""
    for name, rung in _RUNGS:
        try:
            candidate = rung()
        except Exception:
            continue
        if candidate and os.path.isdir(candidate):
            return candidate, name
    return None, "unresolved"


def resolve_plugin_content_root_explained() -> dict:
    """`{path, rung, inner_rung, why, rejected}`: `resolve_plugin_content_root`'s answer plus the content ladder's inner
    rung, the reason it won and every candidate it skipped as `<rung>|<root>|rejected:<reason>`. A path won by a later
    rung (clone-root, engine-checkout) has an empty `inner_rung` and a `why` naming that the content ladder resolved nothing."""
    path, rung = resolve_plugin_content_root()
    inner, why, rejected = "", "", []
    try:
        from coordinator_core.resolve_coordinator_clone import resolve_content_root_explained

        ladder_path, inner_rung, ladder_why, skipped = resolve_content_root_explained()
        rejected = list(skipped)
        if rung == "content-ladder" and ladder_path == path:
            inner, why = inner_rung, ladder_why
    except Exception as exc:  # noqa: BLE001 - the explanation never changes the answer
        why = f"content ladder resolved nothing: {exc}"
    if not why:
        why = f"{rung} rung" if path is not None else "no rung resolved"
    return {"path": path, "rung": rung, "inner_rung": inner, "why": why, "rejected": rejected}


@register_op("install.content_root_resolve")
async def _content_root_resolve(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "install.content_root_resolve" handler. Params: {} (none; `repo_root` unused,
    an own-machine probe). Returns {"path": str|None, "rung": str, "inner_rung": str (the content ladder's winning rung,
    "" when another rung won), "why": str, "rejected": [str] (`<rung>|<root>|rejected:<reason>` per skipped candidate), "settings_home": str, "argv": [str],
    "advisory": str}; `path` is None only when no rung resolved, never an error; `argv` is the settings-home
    resolver invocation this in-process resolve stands in for (never spawned, present or not); `advisory` is ""
    unless the settings-home resolver family is incomplete. When a `resolve-coordinator-clone` launcher form
    is absent the result also carries `refusal`, one typed infrastructure refusal record (launcher paths and
    install remedy); a caller treats it as one infrastructure fault, never as premise failures."""
    del params, repo_root
    from coordinator_core.install import resolver_family
    from coordinator_core.resolve_coordinator_clone import family_advisory

    explained = await asyncio.to_thread(resolve_plugin_content_root_explained)
    home, advisory = await asyncio.to_thread(family_advisory)
    argv = [str(Path(home) / "bin" / "resolve-coordinator-clone"), "--content-root"]
    note = resolver_family.selection_note()
    out = {
        **explained, "settings_home": home, "argv": argv, "advisory": advisory,
        "settings_home_selection": note,
    }
    refusal = None
    if _is_windows():
        refusal = resolver_family.launcher_refusal(
            Path(home) / "bin",
            ["resolve-coordinator-clone"],
            is_windows=True,
            engine_root=Path(__file__).resolve().parents[2],
            note=note,
        )
    if refusal is not None:
        out["refusal"] = refusal.as_record()
    return out


def _is_windows() -> bool:
    return os.name == "nt"


def main(argv: Optional[List[str]] = None) -> int:
    explained = resolve_plugin_content_root_explained()
    path = explained["path"]
    if path is None:
        sys.stderr.write("content_root_resolve: no plugin content root found\n")
        return 1
    sys.stdout.write(path + "\n")
    sys.stderr.write(
        f"rung={explained['rung']} inner_rung={explained['inner_rung']} why={explained['why']}"
        f" rejected={';'.join(explained['rejected'])}\n"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
