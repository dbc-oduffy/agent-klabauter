"""Shapes for the requirement-coverage check: the declared scope and the report it yields."""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any, Optional, TypedDict

from coordinator_core.roadmap import census

COVERED = "COVERED"
SCOPE_SMALLER_THAN_REQUIREMENT = "SCOPE_SMALLER_THAN_REQUIREMENT"
REQUIREMENT_SCOPE_UNDECLARED = "REQUIREMENT_SCOPE_UNDECLARED"
UNCHECKABLE = "UNCHECKABLE"
VERDICTS = (COVERED, SCOPE_SMALLER_THAN_REQUIREMENT, REQUIREMENT_SCOPE_UNDECLARED, UNCHECKABLE)

RED_VERDICTS = (SCOPE_SMALLER_THAN_REQUIREMENT, REQUIREMENT_SCOPE_UNDECLARED, UNCHECKABLE)

#: What to add when a plan declares no scope; the one message for both verdict routes and the report.
REQUIREMENT_SCOPE_UNDECLARED_REMEDY = (
    "no requirement_scope declared; add `falsifier.requirement_scope` (sites_command, roots) to the plan's "
    "prime_exit_criterion; an UNCHECKABLE result is acceptable for a command falsifier"
)


_NESTED_QUANTIFIER = re.compile(
    r"\((?:[^()\\]|\\.)*[+*](?:[^()\\]|\\.)*\)[+*{]|\((?:[^()\\]|\\.)*\|(?:[^()\\]|\\.)*\)[+*]"
)


def screen_pattern(pattern: str) -> Optional[str]:
    """The refusal naming why `pattern` is not scan-safe (invalid regex or a nested quantifier), else None."""
    try:
        re.compile(pattern)
    except re.error as exc:
        return f"not a valid regex: {exc}"
    if _NESTED_QUANTIFIER.search(pattern):
        return "nested quantifier risks catastrophic backtracking"
    return None


@dataclass(frozen=True)
class RequirementScope:
    """The requirement's site census beside the instrument's roots and match rule."""

    sites_command: str
    roots: tuple[str, ...]
    match: Optional[str] = None

    @classmethod
    def from_dict(cls, raw: Any) -> "RequirementScope":
        """Raises ValueError on a missing, ill-typed or census-refused field."""
        if not isinstance(raw, dict):
            raise ValueError("requirement_scope is not a mapping")
        unknown = set(raw) - {"sites_command", "roots", "match"}
        if unknown:
            raise ValueError(f"requirement_scope has unknown keys {sorted(unknown)}")
        cmd = raw.get("sites_command")
        if not isinstance(cmd, str) or not cmd.strip():
            raise ValueError("'sites_command' missing or not a non-empty string")
        refusal = census.screen(cmd)
        if refusal is not None:
            raise ValueError(f"'sites_command' is not census-form: {refusal}")
        roots = raw.get("roots")
        if (
            not isinstance(roots, (list, tuple))
            or not roots
            or not all(isinstance(r, str) and r.strip() for r in roots)
        ):
            raise ValueError("'roots' must be a non-empty list of non-empty strings")
        for r in roots:
            if r.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", r) or ".." in r.replace("\\", "/").split("/"):
                raise ValueError(f"root {r!r} is not repo-relative")
        match = raw.get("match")
        if match is not None:
            if not isinstance(match, str):
                raise ValueError("'match' must be a string or null")
            refusal = screen_pattern(match)
            if refusal is not None:
                raise ValueError(f"'match' {refusal}")
        return cls(sites_command=cmd.strip(), roots=tuple(r.strip() for r in roots), match=match)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["roots"] = list(self.roots)
        return d


class CoverageReport(TypedDict):
    """Outcome of comparing the requirement's sites with the instrument's reach."""

    verdict: str
    requirement_sites: list[str]
    instrument_roots: list[str]
    instrument_match: Optional[str]
    missed_sites: list[str]
