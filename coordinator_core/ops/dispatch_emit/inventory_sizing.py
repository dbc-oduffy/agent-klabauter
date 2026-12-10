"""Per-plan sizing binding for inventory-mode emit.

`inventory_plan_sizings` maps each inventoried plan to its own `sizing_object`, and refuses at emit
time, naming every offending plan, so no row ever borrows another plan's sizing.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Sequence

import yaml

from coordinator_core.frontmatter.primitives import read_fm_field_unquoted, split_frontmatter


def _posix(path: str) -> str:
    text = str(path).replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def _record_plan(record: Path) -> str | None:
    """The record's top-level `plan:` as a POSIX string, None when absent; ValueError when unparseable."""
    try:
        doc = yaml.safe_load(record.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError(str(exc)) from exc
    value = doc.get("plan") if isinstance(doc, dict) else None
    return _posix(value) if isinstance(value, str) and value.strip() else None


def inventory_plan_sizings(repo_root: str | Path, plan_paths: Sequence[str]) -> dict[str, str]:
    """Map each distinct plan path (POSIX, repo-relative) to its frontmatter `sizing_object`.

    Refuses with one `ValueError`, never returning a partial map, when a plan: has an unreadable file,
    absent frontmatter or a missing, empty or `null` `sizing_object` ("emit refused: inventory plan(s)
    without sizing_object: <p1>, <p2>"); names a sizing record that is absent or unreadable on disk;
    names a record whose `plan:` field is set to a different plan; or shares its sizing path with
    another inventoried plan. Every offender is named.
    """
    root = Path(repo_root)
    sizings: dict[str, str] = {}
    missing: list[str] = []
    for raw in plan_paths:
        key = _posix(raw)
        if key in sizings or key in missing:
            continue
        sized = ""
        try:
            split = split_frontmatter((root / key).read_text(encoding="utf-8"))
        except OSError:
            split = None
        if split is not None:
            value = read_fm_field_unquoted(split.fm_text, "sizing_object")
            sized = value if value and value != "null" else ""
        if sized:
            sizings[key] = sized
        else:
            missing.append(key)
    problems: list[str] = []
    if missing:
        problems.append("emit refused: inventory plan(s) without sizing_object: " + ", ".join(missing))
    owners: dict[str, list[str]] = {}
    for plan, sized in sizings.items():
        owners.setdefault(_posix(sized), []).append(plan)
    for sized, plans in owners.items():
        if len(plans) > 1:
            problems.append(f"emit refused: inventory plans {', '.join(plans)} share sizing_object {sized}")
            continue
        plan = plans[0]
        if sized.startswith("/") or ".." in sized.split("/") or re.match(r"^[A-Za-z]:", sized):
            problems.append(f"emit refused: inventory plan {plan} sizing_object {sized} is outside the repo root")
            continue
        try:
            claimed = _record_plan(root / sized)
        except ValueError:
            problems.append(f"emit refused: inventory plan {plan} sizing_object {sized} is absent or unreadable")
            continue
        if claimed is not None and claimed != plan:
            problems.append(
                f"emit refused: inventory plan {plan} sizing_object {sized} belongs to plan {claimed}"
            )
    if problems:
        raise ValueError("; ".join(problems))
    return sizings
