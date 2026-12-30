"""Generate the op catalog, the MCP tool definitions and the op reference doc.

Every output is rendered from `op_contract.build_contract` alone, one contract per
OP_MODULE_MAP key. `--write` regenerates the three files; `--check` renders in
memory and exits 1 naming each file that differs from disk.

Traps: MCP tool names map `.` to `__`; the mapping must stay injective, and
`render_all` raises on a collision. Output bytes are sorted and `\\n`-only.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Dict, List

from coordinator_core.contract.op_contract import build_contract
from coordinator_core.ops._registry_map import OP_MODULE_MAP

_REPO = Path(__file__).resolve().parents[2]
OUTPUTS: Dict[str, Path] = {
    "op-catalog.json": _REPO / "coordinator_core" / "contract" / "op-catalog.json",
    "mcp-tools.json": _REPO / "coordinator_core" / "contract" / "mcp-tools.json",
    "op-catalog.md": _REPO / "docs" / "reference" / "op-catalog.md",
}
_GENERATOR = "python -m coordinator_core.contract.emit_op_catalog --write"
_NAME_MAPPING = "op name with '.' replaced by '__'"


def mcp_tool_name(op: str) -> str:
    return op.replace(".", "__")


def _json(obj: object) -> str:
    return json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def _contracts() -> List[dict]:
    import coordinator_core.ops as ops

    ops._eager_import_all()
    return [build_contract(op).to_dict() for op in sorted(OP_MODULE_MAP)]


def _md_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def render_all() -> Dict[str, str]:
    """Return {output key: file text} for the three generated files."""
    return render_contracts(_contracts())


def render_contracts(contracts: List[dict]) -> Dict[str, str]:
    """Pure: render {output key: file text} from contract dicts, in the order given."""
    tools = []
    seen: Dict[str, str] = {}
    for c in contracts:
        tool = mcp_tool_name(c["name"])
        if tool in seen:
            raise ValueError(
                f"MCP tool name collision: {seen[tool]!r} and {c['name']!r} both map to {tool!r}"
            )
        seen[tool] = c["name"]
        tools.append(
            {"name": tool, "description": c["description"], "inputSchema": c["params_schema"]}
        )

    catalog = {"generated_by": _GENERATOR, "ops": contracts}
    mcp = {"generated_by": _GENERATOR, "name_mapping": _NAME_MAPPING, "tools": tools}

    lines = [
        "<!-- GENERATED FILE: do not edit. Regenerate with:",
        f"     {_GENERATOR} -->",
        "",
        "# Op catalog",
        "",
        f"{len(contracts)} ops, rendered from `build_contract` (one contract per op).",
        "",
        "Every mutating op's `inputSchema` in `mcp-tools.json` lists the param keys dispatch accepts;",
        "it refuses any other, except on a `hooks.*` call carrying a host event. Value types are not",
        'described for most of them. A read-only op without its own schema shows `{"type": "object"}`.',
        "",
        "| Op | Class | Timeout (s) | Module | Summary |",
        "|---|---|---|---|---|",
    ]
    for c in contracts:
        lines.append(
            f"| `{c['name']}` | {c['op_class']} | {c['timeout_s']:g} | "
            f"`{c['module']}` | {_md_cell(c['summary'])} |"
        )
    return {
        "op-catalog.json": _json(catalog),
        "mcp-tools.json": _json(mcp),
        "op-catalog.md": "\n".join(lines) + "\n",
    }


def _disk(path: Path) -> str | None:
    if not path.is_file():
        return None
    return path.read_bytes().decode("utf-8")


def drifted(rendered: Dict[str, str]) -> List[str]:
    return [k for k, text in rendered.items() if _disk(OUTPUTS[k]) != text]


def outputs_for(repo: Path) -> Dict[str, Path]:
    """Return the three generated-file paths under `repo`."""
    return {
        "op-catalog.json": repo / "coordinator_core" / "contract" / "op-catalog.json",
        "mcp-tools.json": repo / "coordinator_core" / "contract" / "mcp-tools.json",
        "op-catalog.md": repo / "docs" / "reference" / "op-catalog.md",
    }


def find_git_top(start: Path) -> Path | None:
    """Return the first ancestor of `start` (itself included) holding `.git`, else None.

    Walks the filesystem; never spawns git.
    """
    start = start.resolve()
    for cand in (start, *start.parents):
        if (cand / ".git").exists():
            return cand
    return None


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="emit_op_catalog")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true")
    mode.add_argument("--check", action="store_true")
    ap.add_argument(
        "--repo",
        type=Path,
        default=None,
        help="repo to write into (default: the git top-level of the cwd)",
    )
    args = ap.parse_args(argv)
    if args.write:
        target = args.repo.resolve() if args.repo is not None else find_git_top(Path.cwd())
        if target is None:
            print("emit_op_catalog: cwd is not inside a git repo; pass --repo PATH", file=sys.stderr)
            return 2
        if (target / "coordinator_core" / "_engine_stamp").exists():
            print(
                f"emit_op_catalog: refusing to write into installed engine clone {target}",
                file=sys.stderr,
            )
            return 2
        outputs = outputs_for(target)
        rendered = render_all()
        for key, text in rendered.items():
            outputs[key].parent.mkdir(parents=True, exist_ok=True)
            with open(outputs[key], "w", encoding="utf-8", newline="\n") as fh:
                fh.write(text)
        return 0
    outputs = outputs_for(args.repo.resolve()) if args.repo is not None else OUTPUTS
    rendered = render_all()
    bad = [k for k, text in rendered.items() if _disk(outputs[k]) != text]
    for key in bad:
        print(f"drift: {outputs[key]}", file=sys.stderr)
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
