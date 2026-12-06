"""Work-class agent routing: read a consumer repo's route table, match a row to its work class,
check an agent type's tool range against the class, and route plan rows to the class's agent type.

The table is `<repo root>/.claude/route-table.json` (`ROUTE_TABLE_RELPATH`); its schema is DoE's
`coordinator/schemas/route-table.schema.json`. This module checks only the fields it
reads, among them the optional boolean work-class key `run_only` (see
`resolve_agent_type`). Absent table: every function here is a no-op and `route_rows`
returns its input list unchanged.

No subprocess and no git spawn anywhere in this module.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import wraps
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Optional, Sequence

from coordinator_core.ops.dispatch_emit.spine_read import UNDECLARED

if TYPE_CHECKING:
    from coordinator_core.hooks.block_unenumerated_agent_type import AgentDefinitionLookup

ROUTE_TABLE_RELPATH = ".claude/route-table.json"
_ROUTING_RELPATHS = (".claude/coordinator.local.md", "coordinator.local.md")

_ON_MISMATCH = ("refuse", "redirect")
_LEVELS = ("warn", "strict")
_ROOT_WALK_MAX_DEPTH = 64


class RouteTableError(ValueError):
    """The route table is present but a field the engine reads is malformed."""


class RouteAdmissionError(ValueError):
    """A row cannot be dispatched under the route table: refused, or no model resolves."""


@dataclass(frozen=True)
class WorkClass:
    id: str
    agent_type: str
    on_mismatch: str
    paths: tuple[str, ...] = ()
    keywords: tuple[str, ...] = ()
    tools: tuple[str, ...] = ()
    triage_agent_type: Optional[str] = None
    required_tools: tuple[str, ...] = ()
    stage_agents: Optional[dict[str, str]] = None
    run_only: bool = False


@dataclass(frozen=True)
class BriefLint:
    patterns: tuple["re.Pattern[str]", ...]
    level: str


@dataclass(frozen=True)
class EditorPython:
    preferred_agent_type: str
    level: str
    tool_names: tuple[str, ...] = ()
    bash_patterns: tuple["re.Pattern[str]", ...] = ()


@dataclass(frozen=True)
class RouteTable:
    default_agent_type: str
    work_classes: tuple[WorkClass, ...]
    agent_tool_ranges: Optional[dict[str, tuple[str, ...]]] = None
    brief_lint: Optional[BriefLint] = None
    editor_python: Optional[EditorPython] = None
    stage_agents: Optional[dict[str, str]] = None


@dataclass(frozen=True)
class RouteDecision:
    agent_type: str
    triage_agent_type: Optional[str]
    work_class: Optional[WorkClass]
    note: Optional[str] = None


@dataclass(frozen=True)
class Admission:
    verdict: str
    target: Optional[str]
    reason: str
    missing: tuple[str, ...] = ()


@dataclass(frozen=True)
class Route:
    """A routed row's dispatch plan. `targets` is the closed set of agent types an agent's redirect
    may name, each with its model; `primary` is always a member."""

    work_class: str
    primary: tuple[str, str]
    targets: dict[str, str]
    triage: Optional[tuple[str, str]] = None

    def to_json(self) -> dict[str, Any]:
        def pair(p: Optional[tuple[str, str]]) -> Optional[dict[str, str]]:
            return None if p is None else {"agent_type": p[0], "model": p[1]}

        return {
            "work_class": self.work_class,
            "triage": pair(self.triage),
            "primary": pair(self.primary),
            "targets": dict(self.targets),
        }


def _where(path: Path, field: str) -> str:
    return f"{path.as_posix()}: {field}"


def _names(value: Any, path: Path, field: str, *, required: bool = False) -> tuple[str, ...]:
    if value is None:
        if required:
            raise RouteTableError(_where(path, f"{field} is required"))
        return ()
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise RouteTableError(_where(path, f"{field} must be a list of non-empty strings"))
    return tuple(value)


def _text(value: Any, path: Path, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RouteTableError(_where(path, f"{field} must be a non-empty string"))
    return value


def _level(value: Any, path: Path, field: str) -> str:
    if value not in _LEVELS:
        raise RouteTableError(_where(path, f"{field} must be one of {', '.join(_LEVELS)}"))
    return value


def _regexes(value: Any, path: Path, field: str) -> tuple["re.Pattern[str]", ...]:
    out = []
    for i, src in enumerate(_names(value, path, field)):
        try:
            out.append(re.compile(src))
        except re.error as exc:
            raise RouteTableError(_where(path, f"{field}[{i}] is not a valid regex ({exc})")) from exc
    return tuple(out)


STAGES = ("plan", "plan_review", "code_review")


def _stage_agents(raw: Any, path: Path, field: str) -> Optional[dict[str, str]]:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise RouteTableError(_where(path, f"{field} must be an object"))
    unknown = [str(k) for k in raw if k not in STAGES]
    if unknown:
        raise RouteTableError(
            _where(path, f"{field} has unknown key {', '.join(unknown)}; allowed: {', '.join(STAGES)}")
        )
    return {k: _text(v, path, f"{field}.{k}") for k, v in raw.items()}


def _parse_class(raw: Any, path: Path, i: int) -> WorkClass:
    field = f"work_classes[{i}]"
    if not isinstance(raw, dict):
        raise RouteTableError(_where(path, f"{field} must be an object"))
    match = raw.get("match")
    if not isinstance(match, dict) or not match:
        raise RouteTableError(_where(path, f"{field}.match must be a non-empty object"))
    paths = _names(match.get("paths"), path, f"{field}.match.paths")
    keywords = _names(match.get("keywords"), path, f"{field}.match.keywords")
    tools = _names(match.get("tools"), path, f"{field}.match.tools")
    if not (paths or keywords or tools):
        raise RouteTableError(_where(path, f"{field}.match names no paths, keywords or tools"))
    on_mismatch = raw.get("on_mismatch")
    if on_mismatch not in _ON_MISMATCH:
        raise RouteTableError(
            _where(path, f"{field}.on_mismatch must be one of {', '.join(_ON_MISMATCH)}")
        )
    triage = raw.get("triage_agent_type")
    if triage is not None:
        triage = _text(triage, path, f"{field}.triage_agent_type")
    run_only = raw.get("run_only", False)
    if not isinstance(run_only, bool):
        raise RouteTableError(_where(path, f"{field}.run_only must be a boolean"))
    return WorkClass(
        run_only=run_only,
        id=_text(raw.get("id"), path, f"{field}.id"),
        agent_type=_text(raw.get("agent_type"), path, f"{field}.agent_type"),
        on_mismatch=on_mismatch,
        paths=paths,
        keywords=keywords,
        tools=tools,
        triage_agent_type=triage,
        required_tools=_names(raw.get("required_tools"), path, f"{field}.required_tools"),
        stage_agents=_stage_agents(raw.get("stage_agents"), path, f"{field}.stage_agents"),
    )


def _parse_table(data: Any, path: Path) -> RouteTable:
    if not isinstance(data, dict):
        raise RouteTableError(_where(path, "the table must be a JSON object"))
    if data.get("schema_version") != 1 or isinstance(data.get("schema_version"), bool):
        raise RouteTableError(_where(path, "schema_version must be 1"))
    default = _text(data.get("default_agent_type"), path, "default_agent_type")
    raw_classes = data.get("work_classes")
    if not isinstance(raw_classes, list):
        raise RouteTableError(_where(path, "work_classes must be a list"))
    classes = tuple(_parse_class(c, path, i) for i, c in enumerate(raw_classes))

    ranges = None
    raw_ranges = data.get("agent_tool_ranges")
    if raw_ranges is not None:
        if not isinstance(raw_ranges, dict):
            raise RouteTableError(_where(path, "agent_tool_ranges must be an object"))
        ranges = {
            str(k): _names(v, path, f"agent_tool_ranges.{k}", required=True)
            for k, v in raw_ranges.items()
        }

    lint = None
    raw_lint = data.get("brief_lint")
    if raw_lint is not None:
        if not isinstance(raw_lint, dict):
            raise RouteTableError(_where(path, "brief_lint must be an object"))
        if "prescribed_method_patterns" not in raw_lint:
            raise RouteTableError(_where(path, "brief_lint.prescribed_method_patterns is required"))
        lint = BriefLint(
            patterns=_regexes(raw_lint["prescribed_method_patterns"], path, "brief_lint.prescribed_method_patterns"),
            level=_level(raw_lint.get("level"), path, "brief_lint.level"),
        )

    editor = None
    raw_editor = data.get("editor_python")
    if raw_editor is not None:
        if not isinstance(raw_editor, dict):
            raise RouteTableError(_where(path, "editor_python must be an object"))
        if "tool_names" not in raw_editor and "bash_patterns" not in raw_editor:
            raise RouteTableError(_where(path, "editor_python needs tool_names or bash_patterns"))
        editor = EditorPython(
            preferred_agent_type=_text(
                raw_editor.get("preferred_agent_type"), path, "editor_python.preferred_agent_type"
            ),
            level=_level(raw_editor.get("level"), path, "editor_python.level"),
            tool_names=_names(raw_editor.get("tool_names"), path, "editor_python.tool_names"),
            bash_patterns=_regexes(raw_editor.get("bash_patterns"), path, "editor_python.bash_patterns"),
        )

    return RouteTable(
        default_agent_type=default,
        work_classes=classes,
        agent_tool_ranges=ranges,
        brief_lint=lint,
        editor_python=editor,
        stage_agents=_stage_agents(data.get("stage_agents"), path, "stage_agents"),
    )


_TABLE_CACHE: dict[str, tuple[int, int, RouteTable]] = {}


def load_route_table(repo_root: "str | os.PathLike[str]") -> Optional[RouteTable]:
    """The repo's route table, or `None` when `ROUTE_TABLE_RELPATH` does not exist.

    Raises `RouteTableError` naming the field when the file is present and malformed. The parse is
    memoised on (path, mtime_ns, size).
    """
    path = Path(repo_root) / ROUTE_TABLE_RELPATH
    try:
        st = path.stat()
    except OSError:
        return None
    key = str(path)
    cached = _TABLE_CACHE.get(key)
    if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RouteTableError(_where(path, f"unreadable or not valid JSON ({exc})")) from exc
    table = _parse_table(data, path)
    _TABLE_CACHE[key] = (st.st_mtime_ns, st.st_size, table)
    return table


def repo_root_of(cwd: Optional[str]) -> Optional[Path]:
    """The nearest ancestor of `cwd` holding a route table, else the nearest holding `.git`.

    Stat-only walk-up, bounded depth; `None` when `cwd` is falsy or neither is found.
    """
    if not cwd:
        return None
    try:
        current = Path(os.path.abspath(cwd))
    except (OSError, ValueError):
        return None
    for _ in range(_ROOT_WALK_MAX_DEPTH):
        try:
            if (current / ROUTE_TABLE_RELPATH).exists() or (current / ".git").exists():
                return current
        except OSError:
            return None
        if current.parent == current:
            return None
        current = current.parent
    return None


def _posix(path: str) -> str:
    p = path.replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def match_work_class(
    table: RouteTable, *, writes: Sequence[str] = (), title: str = "", body: str = ""
) -> Optional[WorkClass]:
    """The first class in list order whose any-of match fires, else `None`.

    paths: glob over the POSIX-normalised write paths. keywords: case-insensitive in title or body.
    tools: substring in body.
    """
    norm = [_posix(w) for w in writes]
    haystack = f"{title}\n{body}".lower()
    for cls in table.work_classes:
        if any(fnmatch.fnmatchcase(w, pat) for pat in cls.paths for w in norm):
            return cls
        if any(kw.lower() in haystack for kw in cls.keywords):
            return cls
        if any(t in body for t in cls.tools):
            return cls
    return None


def covers(tool_range: Optional[Sequence[str]], required: Sequence[str]) -> bool:
    """True when every required entry is matched by some tool in `tool_range`.

    A tool `t` matches required `r` when `t == r`, `t` starts with `r` and `r` ends in `__` (an MCP
    server prefix), or `t` ends in `*` and `r` starts with `t[:-1]`. An unknown range (`None`)
    covers nothing.
    """
    if not required:
        return True
    if not tool_range:
        return False

    def matched(r: str) -> bool:
        return any(
            t == r
            or (r.endswith("__") and t.startswith(r))
            or (t.endswith("*") and r.startswith(t[:-1]))
            for t in tool_range
        )

    return all(matched(r) for r in required)


class _Definitions:
    """Share agent-definition lookups across the stages of one compose."""

    def __init__(self) -> None:
        self._defs: Optional[AgentDefinitionLookup] = None

    def get(self, agent_type: str) -> Optional[dict]:
        snapshot = _COMPOSE_DEFINITIONS.get() or self
        if snapshot._defs is None:
            from coordinator_core.hooks.block_unenumerated_agent_type import AgentDefinitionLookup

            snapshot._defs = AgentDefinitionLookup()
        return snapshot._defs.get(agent_type)


_COMPOSE_DEFINITIONS: ContextVar[Optional[_Definitions]] = ContextVar("compose_agent_definitions", default=None)


def with_compose_definitions(compose: Callable[..., str]) -> Callable[..., str]:
    @wraps(compose)
    def call(*args: Any, **kwargs: Any) -> str:
        token = _COMPOSE_DEFINITIONS.set(_Definitions())
        try:
            return compose(*args, **kwargs)
        finally:
            _COMPOSE_DEFINITIONS.reset(token)

    return call


def _parse_tools(raw: Any) -> Optional[tuple[str, ...]]:
    if isinstance(raw, str):
        items = [t.strip() for t in raw.split(",")]
    elif isinstance(raw, list):
        items = [str(t).strip() for t in raw]
    else:
        return None
    tools = tuple(t for t in items if t)
    return tools or None


def agent_tool_range(
    agent_type: str, table: Optional[RouteTable], *, _defs: Optional[_Definitions] = None
) -> Optional[tuple[str, ...]]:
    """`table.agent_tool_ranges[agent_type]` when listed, else the definition's `tools:`.

    `None` means no readable range (a harness built-in, an uninstalled plugin, no `tools:` key),
    which `covers` treats as covering nothing.
    """
    if table is not None and table.agent_tool_ranges is not None and agent_type in table.agent_tool_ranges:
        return table.agent_tool_ranges[agent_type]
    fm = (_defs or _Definitions()).get(agent_type)
    return None if fm is None else _parse_tools(fm.get("tools"))


def _missing(tool_range: Optional[Sequence[str]], required: Sequence[str]) -> list[str]:
    return [r for r in required if not covers(tool_range, [r])]


def admit(
    agent_type: str, work_class: WorkClass, table: RouteTable, *, _defs: Optional[_Definitions] = None
) -> Admission:
    """admit when `agent_type`'s range covers the class's required tools; otherwise the class's
    `on_mismatch` verdict, with `target` the class agent type under redirect."""
    missing = tuple(_missing(agent_tool_range(agent_type, table, _defs=_defs), work_class.required_tools))
    if not missing:
        return Admission("admit", None, "")
    reason = (
        f"agent {agent_type} lacks {', '.join(missing)} for work class {work_class.id}; "
        f"dispatch {work_class.agent_type}"
    )
    if work_class.on_mismatch == "redirect":
        return Admission("redirect", work_class.agent_type, reason, missing)
    return Admission("refuse", None, reason, missing)


def _executor_type() -> str:
    from coordinator_core.ops.dispatch_emit import emit

    return emit._EXECUTOR_AGENT_TYPE


def _em_family_model_name(agent_type: str) -> str:
    """The model the invoking EM's family resolves `agent_type` to, for advice text; claude when no EM resolves."""
    from coordinator_core.ops.dispatch_emit.em_family import em_family, family_model

    return family_model(em_family(None) or "claude", agent_type)


def _model_of(
    agent_type: str, defs: _Definitions, override: Optional[str] = None
) -> str:
    from coordinator_core.hooks.block_unenumerated_agent_type import declared_model_pin
    from coordinator_core.ops.dispatch_emit import emit

    if agent_type in emit._AGENT_MODELS:
        return emit.resolve_agent_model(agent_type)
    if override:
        return emit.resolve_agent_model(agent_type, override)
    fm = defs.get(agent_type)
    if fm is None:
        plugin = agent_type.partition(":")[0]
        raise RouteAdmissionError(
            f"routed agent {agent_type} not found in installed plugins (is {plugin} installed?)"
        )
    model = declared_model_pin(fm)
    if not model:
        raise RouteAdmissionError(
            f"routed agent {agent_type} has no model pin; add model: {_em_family_model_name(agent_type)} "
            "to its definition or agent_model to the row"
        )
    return emit.resolve_agent_model(agent_type, model)


def _row_writes(row: Any) -> list[str]:
    writes = [] if row.writes is UNDECLARED else [str(w) for w in row.writes]
    for prefix in row.writes_under or ():
        writes.append(_posix(str(prefix)).rstrip("/") + "/")
    return writes


def _authors_code(row: Any) -> bool:
    """True for a row that writes files rather than only running tests or tools.

    `change_kind == "code-edit"`, or an unset `change_kind` with declared writes and no
    `verification_runs`.
    """
    if row.change_kind is not None:
        return row.change_kind == "code-edit"
    return bool(_row_writes(row)) and not row.verification_runs


_DOC_SUFFIXES = frozenset({".md", ".yaml", ".yml", ".txt", ".rst"})
_UE_CONTENT_SUFFIXES = frozenset({".uasset", ".umap", ".ubulk", ".uexp", ".uplugin", ".uproject"})
_DOC_TEST_SEGMENTS = frozenset({"docs", "doc", "tests", "test"})


def _is_doc_test_yaml(path: str) -> bool:
    p = _posix(path).rstrip("/").lower()
    name = p.rsplit("/", 1)[-1]
    suffix = os.path.splitext(name)[1]
    if suffix in _UE_CONTENT_SUFFIXES:
        return False
    if suffix in _DOC_SUFFIXES:
        return True
    segments = p.split("/")[:-1] if "." in name else p.split("/")
    return (
        any(s in _DOC_TEST_SEGMENTS for s in segments)
        or name.startswith("test_")
        or name.endswith(("_test.py", ".test.ts"))
    )


def writes_are_docs_tests_yaml(writes: Sequence[str]) -> bool:
    """True when `writes` is non-empty and every path is a doc, test or yaml file, never UE content.

    Paths are POSIX-normalised, so a backslash path classifies like its `/` form. A UE content
    suffix (`.uasset`, `.umap`, ...) is never a doc or test whatever directory holds it.
    """
    return bool(writes) and all(_is_doc_test_yaml(w) for w in writes)


def _outside_footprint(cls: WorkClass, writes: Sequence[str]) -> bool:
    """True when `writes` is non-empty and either all of it is docs/tests/yaml, or `cls` declares
    path globs and none of the writes matches one."""
    if not writes:
        return False
    if writes_are_docs_tests_yaml(writes):
        return True
    if not cls.paths:
        return False
    norm = [_posix(w) for w in writes]
    return not any(fnmatch.fnmatchcase(w, pat) for pat in cls.paths for w in norm)


def resolve_agent_type(
    row: Any, table: RouteTable, *, _defs: Optional[_Definitions] = None
) -> Optional[RouteDecision]:
    """The agent type `row` dispatches with under `table`, or `None` for a row the table leaves alone.

    Only a row whose derived type is the executor, or one that names an `agent_type`, is routed.
    First matching class in list order wins. A derived executor row takes the class agent type
    (triage first when the class sets one), or `default_agent_type` when no class matches. An
    explicit non-executor type is admitted when it covers the class's required tools; otherwise `refuse` raises
    `RouteAdmissionError` and `redirect` re-points the row at the class agent type.

    A class marked `run_only` (route-table work-class key `run_only: true`) is a fence for running
    work, not authoring: a code-authoring row (`_authors_code`) matching it stays on the executor,
    and an explicit type naming the class's agent (or its triage agent) is redirected to the
    executor with a note. The class still routes rows that do not author code.

    A matched class does not claim a row whose declared writes all fall outside its path globs, or
    are all docs/tests/yaml files (`_outside_footprint`, even for a keyword-only class): a derived
    executor row stays on the executor, an explicit row naming the class's agent (or its triage
    agent) is redirected to the executor with a note, and any other explicit type is left alone. A
    row with no declared writes, or a keyword-only class and a row writing other files, keeps
    keyword/tool routing.

    A row whose explicit `agent_type` is the executor is never redirected or refused, inside a
    class footprint or outside it: the row's own naming wins over the table, and `None` is
    returned. Explicit non-executor types keep `admit` semantics.
    """
    from coordinator_core.ops.dispatch_emit import emit

    try:
        base = emit._row_agent_type(row)
    except Exception:
        return None  # the composer's own call raises this same refusal
    explicit = bool(row.agent_type)
    if not explicit and base != emit._EXECUTOR_AGENT_TYPE:
        return None

    defs = _defs or _Definitions()
    writes = _row_writes(row)
    cls = match_work_class(table, writes=writes, title=row.title or "", body=row.body or "")
    if cls is not None and _outside_footprint(cls, writes):
        executor = emit._EXECUTOR_AGENT_TYPE
        if explicit and base in (cls.agent_type, cls.triage_agent_type):
            return RouteDecision(
                executor, None, None, f"{row.id} redirected to {executor}: writes fall outside class {cls.id} paths"
            )
        return None
    if cls is None:
        if explicit or table.default_agent_type == base:
            return None
        return RouteDecision(table.default_agent_type, None, None, f"{row.id} -> {table.default_agent_type} (default)")

    if cls.run_only and _authors_code(row):
        executor = emit._EXECUTOR_AGENT_TYPE
        if base == executor:
            return None
        if base in (cls.agent_type, cls.triage_agent_type):
            return RouteDecision(
                executor, None, None, f"{row.id} redirected to {executor}: class {cls.id} is run-only"
            )

    if explicit:
        if base == emit._EXECUTOR_AGENT_TYPE:
            return None
        verdict = admit(base, cls, table, _defs=defs)
        if verdict.verdict == "admit":
            return RouteDecision(base, None, cls)
        if verdict.verdict == "refuse":
            raise RouteAdmissionError(f"row {row.id}: {verdict.reason}")
        return RouteDecision(cls.agent_type, None, cls, f"{row.id} redirected: {verdict.reason}")

    note = None if cls.agent_type == base else f"{row.id} -> {cls.agent_type} (class {cls.id})"
    return RouteDecision(cls.agent_type, cls.triage_agent_type, cls, note)


def run_only_fence(row: Any, repo_root: "str | os.PathLike[str] | None") -> Optional[WorkClass]:
    """The `run_only` work class that fences `row`'s test runs away from its executor, else `None`.

    Fenced means: the row dispatches as the executor, authors code (`_authors_code`), and its writes
    match a `run_only` class of the repo's table (the example-game-repo-control table in a UE repo with none).
    `resolve_agent_type` keeps such a row on the executor and returns `None`; this is the same
    decision, kept visible so the emitter hands the row's test gate to a test-runner leg. An absent
    repo, absent table or malformed table is unfenced; this never raises.
    """
    if not repo_root:
        return None
    from coordinator_core.ops.dispatch_emit import emit

    try:
        if emit._row_agent_type(row) != emit._EXECUTOR_AGENT_TYPE:
            return None
        table = load_route_table(repo_root)
        if table is None:
            table = _plugin_table(repo_root)[0]
        if table is None:
            return None
        writes = _row_writes(row)
        cls = match_work_class(table, writes=writes, title=row.title or "", body=row.body or "")
        if cls is None or _outside_footprint(cls, writes):
            return None
        return cls if cls.run_only and _authors_code(row) else None
    except Exception:
        return None


def route_rows(
    rows: Sequence[Any], repo_root: "str | os.PathLike[str]"
) -> tuple[Sequence[Any], dict[str, Route], list[str]]:
    """Apply the repo's route table to `rows`: `(rows, routes by row id, narration notes)`.

    With no repo table, a UE repo with example-game-repo-control installed routes against the plugin's
    table instead (`_plugin_table`); there any per-row refusal or drift keeps the row on its
    regular type with a `drift:` note and never raises. Otherwise returns `(rows, {}, [])`, the
    same list object. A routed row is rewritten with `_replace(agent_type=..., agent_model=...)`.
    Under a repo-owned table raises `RouteAdmissionError` for a refused row, a class whose agent
    type lacks its own required tools, or a routed type with no model.
    """
    table = load_route_table(repo_root)
    roster: Optional[frozenset] = None
    if table is None:
        table, roster, drift = _plugin_table(repo_root)
        if table is None:
            return rows, {}, ([drift] if drift else [])

    defs = _Definitions()
    executor = _executor_type()
    out: list[Any] = []
    routes: dict[str, Route] = {}
    notes: list[str] = []
    for row in rows:
        if roster is None:
            new_row, route, note = _route_one(row, table, defs, executor)
        else:
            try:
                new_row, route, note = _route_one(row, table, defs, executor)
                absent = sorted(
                    t
                    for t in (new_row.agent_type, route.triage[0] if route and route.triage else None)
                    if t and t.startswith(_EXAMPLE_GAME_REPO_PREFIX) and t not in roster
                )
                if absent:
                    raise RouteAdmissionError(f"{', '.join(absent)} is not in the installed UE plugin roster")
            except RouteAdmissionError as exc:
                out.append(row)
                notes.append(f"drift: row {row.id} stays on {row.agent_type or executor}: {exc}")
                continue
        out.append(new_row)
        if note:
            notes.append(note)
        if route is not None:
            routes[row.id] = route
    return out, routes, notes


_EXAMPLE_GAME_REPO_PREFIX = "holo" + "deck-control:"
_PLUGIN_TABLE_CACHE: dict[str, tuple[int, int, RouteTable]] = {}


def _plugin_table(
    repo_root: "str | os.PathLike[str]",
) -> tuple[Optional[RouteTable], Optional[frozenset], Optional[str]]:
    """`(table, roster, drift note)` from the installed example-game-repo-control manifest for a UE repo.

    `(None, None, None)` for a non-UE repo or no installed manifest; `(None, None, note)` when the
    manifest is unreadable or malformed. Never raises.
    """
    from coordinator_core.ops.dispatch_emit import ue_route_source

    if not ue_route_source.is_ue_repo(repo_root):
        return None, None, None
    path = ue_route_source.example_game_repo_route_table_path()
    if path is None:
        return None, None, None
    root = path.parent.parent if path.parent.name == "routing" else path.parent
    roster = ue_route_source.example_game_repo_roster(root)
    try:
        st = path.stat()
        key = str(path)
        cached = _PLUGIN_TABLE_CACHE.get(key)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return cached[2], roster, None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RouteTableError(_where(path, f"unreadable or not valid JSON ({exc})")) from exc
        table = _parse_table(data, path)
    except (OSError, RouteTableError) as exc:
        return None, None, f"drift: UE plugin route table unusable, rows stay on their regular type: {exc}"
    _PLUGIN_TABLE_CACHE[key] = (st.st_mtime_ns, st.st_size, table)
    return table, roster, None


def _route_one(
    row: Any, table: RouteTable, defs: _Definitions, executor: str
) -> tuple[Any, Optional[Route], Optional[str]]:
    """`(row, route, note)` for one row under `table`; the row is returned as given when unrouted."""
    decision = resolve_agent_type(row, table, _defs=defs)
    if decision is None:
        return row, None, None
    current = row.agent_type or executor
    changed = decision.agent_type != current
    primary_model = _model_of(decision.agent_type, defs, row.agent_model if not changed else None)
    if changed:
        row = row._replace(agent_type=decision.agent_type, agent_model=primary_model)
    cls = decision.work_class
    if cls is None:
        return row, None, decision.note
    lacking = _missing(agent_tool_range(decision.agent_type, table, _defs=defs), cls.required_tools)
    if lacking:
        raise RouteAdmissionError(
            f"row {row.id}: work class {cls.id} routes to {decision.agent_type}, "
            f"which lacks {', '.join(lacking)}"
        )
    triage = None
    if decision.triage_agent_type:
        triage = (decision.triage_agent_type, _model_of(decision.triage_agent_type, defs))
    route = Route(
        work_class=cls.id,
        primary=(decision.agent_type, primary_model),
        targets=_targets(table, cls, decision.agent_type, primary_model, defs),
        triage=triage,
    )
    return row, route, decision.note


_PLUGIN_AGENT_RE = re.compile(r"^[A-Za-z0-9_.-]+:[A-Za-z0-9_.-]+$")
_REVIEW_ROUTED_STAGES = ("plan_review", "code_review")
#: Plan and code reviewer of a UE repo when nothing more specific routes the stage.
UE_STAFF_REVIEWER = "game-dev:staff-game-dev"
_FILE_SUFFIX_RE = re.compile(r"\.[A-Za-z0-9]+$")
_TOKEN_EDGE = "\"'()[]{}<>,;:."


def _frontmatter_block(text: str) -> Optional[str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    for i, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            return "\n".join(lines[1:i])
    return None


def _routing_value(path: Path) -> Any:
    """The raw `review_routing` value of one candidate file, `None` when it does not carry the key."""
    try:
        block = _frontmatter_block(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return None
    if block is None or "review_routing" not in block:
        return None
    import yaml

    try:
        data = yaml.safe_load(block)
    except yaml.YAMLError as exc:
        raise RouteTableError(_where(path, f"frontmatter is not valid YAML: {exc}")) from exc
    if not isinstance(data, dict):
        return None
    value = data.get("review_routing")
    if isinstance(value, str) and not value.strip():
        return None
    return value


def _glob_hits(norm_writes: Sequence[str], pattern: str) -> bool:
    # fnmatch's `**/` needs a `/`, so a root-level file would miss a `**/x` pattern; try the remainder too.
    pats = (pattern, pattern[3:]) if pattern.startswith("**/") else (pattern,)
    return any(fnmatch.fnmatchcase(w, p) for p in pats for w in norm_writes)


def _path_tokens(text: str) -> list[str]:
    """Whitespace/backtick-split tokens of `text` that look like paths: contain `/` or end in a suffix."""
    out: list[str] = []
    for raw in re.split(r"[\s`]+", text):
        tok = raw.lstrip("\"'([{<").rstrip(_TOKEN_EDGE)
        if tok and ("/" in tok or _FILE_SUFFIX_RE.search(tok)):
            out.append(tok)
    return out


def read_review_routing(
    repo_root: "str | os.PathLike[str]", writes: Sequence[str] = ()
) -> Optional[str]:
    """`review_routing` from the frontmatter of `<repo>/.claude/coordinator.local.md`, else of
    `<repo>/coordinator.local.md` (`_ROUTING_RELPATHS`); the first file carrying a non-blank key wins.

    Scalar form: a `plugin:agent` string, returned whatever `writes` is. List form: entries
    `{paths: [glob], reviewer: plugin:agent}`; returns the reviewer of the first entry whose glob
    matches any of `writes` (matched as `match_work_class` matches), `None` when none does or
    `writes` is empty. `None` for an absent file, no frontmatter, an absent key or a blank value.
    Raises `RouteTableError` for a malformed value.
    """
    norm = [_posix(w) for w in writes]
    for rel in _ROUTING_RELPATHS:
        path = Path(repo_root) / rel
        value = _routing_value(path)
        if value is None:
            continue
        if isinstance(value, str):
            if not _PLUGIN_AGENT_RE.match(value):
                raise RouteTableError(_where(path, f"review_routing must be a plugin:agent string, got {value!r}"))
            return value
        if not isinstance(value, list):
            raise RouteTableError(
                _where(path, f"review_routing must be a plugin:agent string or a list, got {value!r}")
            )
        hit: Optional[str] = None
        for i, entry in enumerate(value):
            at = f"review_routing[{i}]"
            if not isinstance(entry, dict):
                raise RouteTableError(_where(path, f"{at} must be a mapping with paths and reviewer"))
            paths, reviewer = entry.get("paths"), entry.get("reviewer")
            if (
                not isinstance(paths, list)
                or not paths
                or not all(isinstance(p, str) and p for p in paths)
            ):
                raise RouteTableError(_where(path, f"{at}.paths must be a non-empty list of strings"))
            if not isinstance(reviewer, str) or not _PLUGIN_AGENT_RE.match(reviewer):
                raise RouteTableError(_where(path, f"{at}.reviewer must be a plugin:agent string, got {reviewer!r}"))
            if hit is None and any(_glob_hits(norm, p) for p in paths):
                hit = reviewer
        return hit
    return None


def resolve_stage_agents(
    repo_root: "str | os.PathLike[str]",
    *,
    ask_text: str,
    writes: Sequence[str] = (),
    defaults: dict[str, str],
) -> dict[str, tuple[str, str]]:
    """Per stage in `STAGES`: `(agent_type, source)` with source `work-class:<id>`, `table`,
    `review_routing`, `ue-default` or `default`.

    Order: first work class carrying `stage_agents[stage]` that matches `writes` or `ask_text`, then
    the table's `stage_agents[stage]`, then `review_routing` (plan_review and code_review only), then
    `UE_STAFF_REVIEWER` for a UE repo (plan_review and code_review only), then `defaults[stage]`.
    Model resolution is the caller's (`_model_of`).

    `review_routing` is read from `.claude/coordinator.local.md` then `coordinator.local.md`, in its
    scalar or path-glob list form (see `read_review_routing`). The list form matches `writes`; when
    `writes` is empty it matches the path-like tokens of `ask_text` instead.
    """
    table = load_route_table(repo_root)
    review = read_review_routing(repo_root, writes or _path_tokens(ask_text))
    from coordinator_core.ops.dispatch_emit import ue_route_source

    ue = ue_route_source.is_ue_repo(repo_root)
    out: dict[str, tuple[str, str]] = {}
    for stage in STAGES:
        resolved: Optional[tuple[str, str]] = None
        if table is not None:
            carriers = tuple(c for c in table.work_classes if c.stage_agents and stage in c.stage_agents)
            if carriers:
                cls = match_work_class(
                    replace(table, work_classes=carriers), writes=writes, body=ask_text
                )
                if cls is not None:
                    resolved = (cls.stage_agents[stage], f"work-class:{cls.id}")
            if resolved is None and table.stage_agents and stage in table.stage_agents:
                resolved = (table.stage_agents[stage], "table")
        if resolved is None and review is not None and stage in _REVIEW_ROUTED_STAGES:
            resolved = (review, "review_routing")
        if resolved is None and stage in _REVIEW_ROUTED_STAGES and ue:
            resolved = (UE_STAFF_REVIEWER, "ue-default")
        out[stage] = resolved or (defaults[stage], "default")
    return out


def _targets(
    table: RouteTable, cls: WorkClass, primary: str, primary_model: str, defs: _Definitions
) -> dict[str, str]:
    candidates = [table.default_agent_type]
    for c in table.work_classes:
        candidates.append(c.agent_type)
        if c.triage_agent_type:
            candidates.append(c.triage_agent_type)
    candidates.extend(table.agent_tool_ranges or ())
    targets = {primary: primary_model}
    for t in candidates:
        if t in targets or not covers(agent_tool_range(t, table, _defs=defs), cls.required_tools):
            continue
        try:
            targets[t] = _model_of(t, defs)
        except RouteAdmissionError:
            continue
    return targets
