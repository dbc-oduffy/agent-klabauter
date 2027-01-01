"""Drop a sizing's `research:` block under the file lock, schema-validated.

A sizing carrying a non-empty research block reads as research to the ask gate and engine-ask
router. Close removes the block and restores the build route in the same mutation when build work remains.

Negative-spec: spawns no process; never adds a key to the sizing; never rewrites a sizing that has no
research block.
"""

from __future__ import annotations

from pathlib import Path
from typing import Mapping, Optional

_SIZING_SCHEMA = Path(__file__).resolve().parents[1] / "frontmatter" / "schemas" / "sizing-object.schema.json"


class ResearchSizingRefused(Exception):
    """str(exc) is the one-line reason the drop was refused."""


def _resolve(root: Path, sizing_rel: str) -> Path:
    from coordinator_core.ops._path_guard import contained_path
    from coordinator_core.session.record_homes import home_dir

    from coordinator_core.session.output_tree_layout import locate

    home = [Path(home_dir(str(root), "sizings"))]
    for cited in (sizing_rel, locate(str(root), sizing_rel)):
        found = contained_path(Path(root) / cited, home)
        if found is not None and found.is_file():
            return found
    # The review stamp moves a sizing into the archive; the archived record is edited in place.
    from coordinator_core.ops._sizing_citation import resolve_sizing_citation

    archived = resolve_sizing_citation(root, sizing_rel)
    if archived is not None and archived.is_file():
        contained = contained_path(archived, [Path(root) / "archive" / "sizings"])
        if contained is not None:
            return contained
    raise ResearchSizingRefused(
        f"sizing {sizing_rel!r} is not a file under the sizings home or the sizings archive"
    )


def _error_keys(text: str) -> set[tuple[str, str]]:
    import yaml

    from coordinator_core.frontmatter.schema_validate import validate_frontmatter

    errors = validate_frontmatter(yaml.safe_load(text) or {}, _SIZING_SCHEMA)
    return {(str(e.get("field", "?")), str(e.get("error", "?"))) for e in errors}


def drop_research_block(root: Path, sizing_rel: str) -> Optional[bytes]:
    """Remove the sizing's `research:` key. Returns the pre-drop bytes when a block was removed, None
    when there was none (nothing written). Refuses with ResearchSizingRefused on a path outside the
    sizings home and archive, a missing file, a lock timeout, or a schema error the removal introduces
    (an error already present before the removal does not refuse). Restores the build route for a
    research-routed sizing with outstanding work. CRLF line endings are preserved."""
    from coordinator_core.frontmatter.primitives import remove_fm_nested_field, replace_fm_field
    from coordinator_core.locked_write import LockTimeout, MutateAbort, locked_rmw

    root = Path(root)
    target = _resolve(root, sizing_rel)
    out: dict[str, bytes] = {}

    def mutate(old: str) -> str:
        new = remove_fm_nested_field(old, "research")
        if new == old:
            return old
        route = _outstanding_build_route(old)
        if route is not None:
            new = replace_fm_field(new, "route", route)
        introduced = _error_keys(new) - _error_keys(old)
        if introduced:
            raise MutateAbort(
                "dropping the research block introduces schema errors: "
                + "; ".join(f"{f}: {e}" for f, e in sorted(introduced))
            )
        raw = target.read_bytes()
        out["before"] = raw
        return new.replace("\n", "\r\n") if b"\r\n" in raw else new

    try:
        locked_rmw(target, mutate, repo_root=root)
    except MutateAbort as exc:
        raise ResearchSizingRefused(str(exc.args[0]) if exc.args else "research drop refused") from exc
    except LockTimeout as exc:
        raise ResearchSizingRefused(f"timed out waiting for the lock on {sizing_rel}: {exc}") from exc
    except OSError as exc:
        raise ResearchSizingRefused(f"cannot edit {sizing_rel}: {exc}") from exc
    return out.get("before")


def _outstanding_build_route(text: str) -> Optional[str]:
    import yaml

    from coordinator_core.ops.dispatch_emit.ask_gate import RUN_TIME_FOOTPRINT_PLACEHOLDER
    from coordinator_core.ops.dispatch_emit.read_only_ask import (
        requests_build, sizing_requests_build,
    )
    from coordinator_core.ops.requirement_register import read_register, unreconciled_rows
    from coordinator_core.sizing_route_table import _BASE_ROUTE_BY_TSHIRT

    doc = yaml.safe_load(text) or {}
    if not isinstance(doc, Mapping) or doc.get("route") != "research":
        return None
    register = read_register(text)
    if register is None:
        return None
    outstanding = unreconciled_rows(register)
    if not outstanding:
        return None
    outstanding_ids = {row["id"] for row in outstanding}
    outstanding_doc = {**doc, "requirement_register": {"rows": [
        row for row in register.rows if row["id"] in outstanding_ids
    ]}}
    writes = doc.get("writes")
    build_writes = isinstance(writes, list) and any(
        isinstance(write, str) and write.strip() and write != RUN_TIME_FOOTPRINT_PLACEHOLDER
        for write in writes
    )
    if _rules_out_builds(doc):
        return None
    estimate = doc.get("estimate")
    size = estimate.get("tshirt") if isinstance(estimate, Mapping) else None
    if not isinstance(size, str):
        return None
    base = _BASE_ROUTE_BY_TSHIRT.get(size)
    if base is None:
        return None
    criterion = doc.get("exit_criterion")
    # A recorded roadmap exit survives research. An unresolved programme whose criterion
    # requires landed changes returns to its PM-gated room without selecting an XL exit.
    recorded_roadmap = size in ("XL", "XXL") and doc.get("xl_exit") == "roadmap"
    detents = doc.get("detents")
    gated_programme = (
        base == "goal-setting"
        and isinstance(detents, list)
        and "goal_setting_pm_gated" in detents
        and isinstance(criterion, Mapping)
        and requests_build(criterion.get("statement"))
    )
    if not (sizing_requests_build(outstanding_doc) or build_writes or recorded_roadmap or gated_programme):
        return None
    accepted = criterion.get("accepted") if isinstance(criterion, Mapping) else None
    if (isinstance(accepted, Mapping) and accepted.get("source") == "engine-size-rule"
            and accepted.get("tshirt") == size):
        recorded = accepted.get("route")
        # resolve_arm admits L's recorded spec-dispatch as the sole size-route override.
        if size == "L" and recorded == "spec-dispatch":
            return recorded
    return base


def _rules_out_builds(doc: Mapping) -> bool:
    """Respect both the shared non-build directives and explicit research-only intent."""
    import re

    from coordinator_core.ops.dispatch_emit.read_only_ask import sizing_rules_out_builds

    register = doc.get("requirement_register")
    rows = register.get("rows", []) if isinstance(register, Mapping) else []
    texts = [doc.get("intent")]
    if isinstance(rows, (list, tuple)):
        texts.extend(row.get("source_text") for row in rows if isinstance(row, Mapping))
    return sizing_rules_out_builds(doc) or any(
        isinstance(text, str) and re.search(r"\b(?:research[- ]only|only research)\b", text, re.I)
        for text in texts
    )


def close_refire_action(root: Path, sizing_rel: str) -> tuple[str, dict]:
    """Describe the next action against the committed route, including any route decision."""
    import yaml

    from coordinator_core.ops.dispatch_emit.sizing_fire import effective_route
    from coordinator_core.sizing_route_table import _BASE_ROUTE_BY_TSHIRT
    from coordinator_core.warp_fire import fire_command

    doc = yaml.safe_load(_resolve(root, sizing_rel).read_text(encoding="utf-8")) or {}
    route = effective_route(doc)
    refire = {"op": "engine-ask refire", "fire": fire_command(sizing_rel)}
    estimate = doc.get("estimate")
    size = estimate.get("tshirt") if isinstance(estimate, Mapping) else None
    detents = doc.get("detents")
    programme_hold = (
        route == "research" and not doc.get("research")
        and isinstance(size, str) and _BASE_ROUTE_BY_TSHIRT.get(size) == "goal-setting"
        and isinstance(detents, list) and "goal_setting_pm_gated" in detents
    )
    no_build = _rules_out_builds(doc)
    if (route == "goal-setting" or programme_hold) and doc.get("xl_exit") is None and not no_build:
        return (
            "goal-setting remains PM-gated; after an explicit roadmap route decision, amend the route and refire",
            {"op": "sizing-assemble amend-route",
             "requires": "explicit roadmap route decision",
             "argv": ["--amend-route", sizing_rel, "--route", "roadmap"],
             "then": refire},
        )
    if (route == "research" and not doc.get("research")) or no_build:
        return (
            "reconcile the outstanding rows with research.close and met_by naming the landed commits",
            {"op": "research.close", "requires": "evidence for the outstanding rows"},
        )
    return (
        "the fire starts the build, not research; or re-run research.close with met_by naming the landed commit per open row",
        refire,
    )
