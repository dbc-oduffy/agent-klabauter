"""No composed run prompt names a cross-run file of PM words, and one run's ask records stay within the load limit."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_compose, requirements_ledger as rl, run_notes
from coordinator_core.ops.dispatch_emit.ask_stage import stage
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW, write_run_scripts

_RUN = "run-1"
_LINKED = "run-0"

_CROSS_RUN = re.compile(r"state/records/ask-index|state/pm-rulings")
_ASK_FILE = re.compile(r"state/warp/([^/\s'\"`]+)/(?:ask|relayed-ask|pm-intent|requirements)\.md")
_STATE_OR_DOCS = re.compile(r"(?<![\w-])(?:state|docs)/[\w./<>{}$-]+")
_PM_NAME = re.compile(r"verbatim|pm-words|pm-turns|pm-intent")
_OWN_PLACEHOLDERS = frozenset({"<run>", "<run_id>"})


def violations(text: str, run_dirs: set[str]) -> list[str]:
    """Every cross-run PM-words path `text` names; `run_dirs` are this run's id and the ids it links to."""
    own = run_dirs | _OWN_PLACEHOLDERS
    found = [m.group(0) for m in _CROSS_RUN.finditer(text)]
    found += [m.group(0) for m in _ASK_FILE.finditer(text) if m.group(1) not in own]
    for match in _STATE_OR_DOCS.finditer(text):
        parts = match.group(0).rstrip("./").split("/")
        run_scoped = len(parts) > 3 and parts[:2] == ["state", "warp"] and parts[2] in own
        if _PM_NAME.search(parts[-1]) and not run_scoped:
            found.append(match.group(0))
    return found


def _compose(repo_root: str, sink: dict, **over) -> str:
    return ask_compose.compose_ask_script(
        repo_root=repo_root, run_id=_RUN, session_id=None,
        wrap_stage=lambda text: ("  async function planBlitz(args) {\n    return { ready: [] };\n  }", ["Size", "Plan"]),
        plan_blitz_text="stub", staged_out=sink, **REVIEW_KW, **over,
    )


_ROUTES = {
    "pm-ask": {"prompt": "add a thing", "sizing_rel": None},
    "relayed-ask": {"prompt": "add a thing", "sizing_rel": None, "ask_source": "relayed"},
    "sizing": {"prompt": None, "sizing_rel": "state/sizings/x.yaml"},
    "linked-run": {"prompt": None, "sizing_rel": "state/sizings/x.yaml", "prior_run_ids": (_LINKED,)},
}


@pytest.mark.parametrize("route", sorted(_ROUTES))
def test_no_composed_prompt_names_a_cross_run_pm_file(route: str) -> None:
    sink: dict[str, str] = {}
    script = _compose("REPO", sink, **_ROUTES[route])
    run_dirs = {_RUN, *_ROUTES[route].get("prior_run_ids", ())}
    assert _ASK_FILE.search(script), "the scan reads no ask-file path, so it proves nothing"
    assert sink
    for name, text in {"script": script, **sink}.items():
        assert violations(text, run_dirs) == [], name


@pytest.mark.parametrize("line", [
    "Read state/records/ask-index/2026-10/2026-10-01.md in full.",
    "Read every file under REPO/state/records/ask-index first.",
    "Read state/pm-rulings/_verbatims/2026-10.jsonl.",
    "Read state/pm-rulings/register.jsonl in full.",
    "Read REPO/state/warp/run-9/requirements.md in full.",
    "Read state/warp/run-9/pm-intent.md when it exists.",
    "Read state/pm-intent.md first.",
    "Read docs/wiki/pm-turns.md first.",
])
def test_a_planted_cross_run_line_is_caught(line: str) -> None:
    sink: dict[str, str] = {}
    script = _compose("REPO", sink, **_ROUTES["sizing"])
    assert violations(f"{script}\n{line}\n", {_RUN})


def test_own_linked_and_query_mentions_are_not_violations() -> None:
    text = (
        "Read REPO/state/warp/run-1/pm-intent.md and state/warp/run-0/requirements.md, "
        "state/warp/<run>/relayed-ask.md, then coordinator-invoke rulings.search '{\"scope\":[\"x\"]}'."
    )
    assert violations(text, {_RUN, _LINKED}) == []


_PLAN_REL = "docs/plans/2026-10-01-load-fixture.md"
_SIZING_REL = "state/sizings/2026-10-01-load-fixture.yaml"


def _plan(sizing_line: str) -> str:
    return f"""---
deliverable_id: dlv-load-abc123
{sizing_line}---
# Fixture plan

## Problem

One row.

## Tasks

```yaml plan-tasks
- id: C1
  title: first
  change_kind: code-edit
  surface: pkg/a.py
  writes:
    - pkg/a.py
```
"""


def _repo(root: Path, route: str, rows: list[str]) -> tuple[Path, dict]:
    """A repo whose run is staged by `route`, holding `rows` as open revisions."""
    (root / ".git").mkdir()
    (root / "docs" / "plans").mkdir(parents=True)
    (root / "state" / "sizings").mkdir(parents=True)
    write_run_scripts(root, _RUN)
    sizing = {
        "schema": "sizing-object", "intent": "Fix the thing", "estimate": {"tshirt": "XS", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "exit_criterion": {"statement": "it works", "accepted": None},
        "deliverable_id": "dlv-load-abc123",
        "requirement_register": {"rows": [
            {"id": f"R{i + 1}", "source_text": text, "status": "open", "surface": "internal",
             "anchor": "revision@2026-10-01T00:00:00Z"}
            for i, text in enumerate(rows)
        ]},
    }
    (root / _SIZING_REL).write_text(yaml.safe_dump(sizing, width=10**6), encoding="utf-8", newline="\n")
    record = root / "state" / "warp" / _RUN
    record.mkdir(parents=True)
    (record / "run.json").write_text("{}", encoding="utf-8")
    if route == "xs":
        return record, {"sizing_rel": _SIZING_REL, "writes": ["pkg/a.py"]}
    bound = f"sizing_object: {_SIZING_REL}\n" if route == "plan-bound" else ""
    (root / _PLAN_REL).write_text(_plan(bound), encoding="utf-8", newline="\n")
    if route == "plan-unbound":
        queued = [json.dumps({"text": text, "at": "2026-10-01T00:00:00Z"}) for text in rows]
        (record / rl.INBOX_FILE).write_text("\n".join(queued) + "\n", encoding="utf-8")
        assert rl._write_view(root, record, _RUN) is not None
    return record, {"plan_rel": _PLAN_REL}


def _stage_the_revise_prompts(root: Path, record: Path, sizing_rel: str | None) -> None:
    """Write `prompts/revise-*.md` as the composed run stages them."""
    sink: dict[str, str] = {}
    _compose(
        root.as_posix(), sink, prompt=None if sizing_rel else "add a thing", sizing_rel=sizing_rel,
        carried_notes=rl.carried_notes(root, _RUN),
    )
    (record / "prompts").mkdir(exist_ok=True)
    for name in ("revise-notes", "revise-requirements"):
        if name in sink:
            (record / "prompts" / f"{name}.md").write_bytes(sink[name].encode("utf-8"))


def _loaded(record: Path) -> int:
    names = ("requirements.md", "ask.md", "relayed-ask.md", "pm-intent.md",
             "prompts/revise-notes.md", "prompts/revise-requirements.md")
    return sum((record / n).stat().st_size for n in names if (record / n).is_file())


_SHORT_ROWS = ["keep the count", "name the file"]
_CASES = {
    "ordinary": (_SHORT_ROWS, {"ask.md": 200}, []),
    "view-must-shrink": (
        [f"row {i}\n" + "r" * 1800 for i in range(3)],
        {"ask.md": 4000, "relayed-ask.md": 3000},
        [f"note {i}\n" + "n" * 1500 for i in range(3)],
    ),
    "long-revision-row": (["long row\n" + "v" * 9000], {"ask.md": 500}, []),
}
_ROUTE_NAMES = ("plan-bound", "plan-unbound", "xs")


def _write_asks(record: Path, asks: dict[str, int]) -> dict[str, bytes]:
    for name, size in asks.items():
        (record / name).write_bytes(b"a" * size)
    return {name: (record / name).read_bytes() for name in asks}


@pytest.mark.parametrize("case", sorted(_CASES))
@pytest.mark.parametrize("route", _ROUTE_NAMES)
def test_a_staged_run_loads_no_more_than_the_limit(tmp_path: Path, monkeypatch, route: str, case: str) -> None:
    monkeypatch.chdir(tmp_path)
    rows, asks, notes = _CASES[case]
    record, params = _repo(tmp_path, route, rows)
    written = _write_asks(record, asks)
    if notes:
        (record / rl.NOTES_FILE).write_text(
            "".join(json.dumps({"note": n, "at": "2026-10-01T10:00:00Z"}) + "\n" for n in notes), encoding="utf-8",
        )
    report: dict = {}
    stage(tmp_path, run_id=_RUN, family_report=report, **params)
    _stage_the_revise_prompts(tmp_path, record, None if route == "plan-unbound" else _SIZING_REL)

    assert (record / "requirements.md").is_file()
    if case == "long-revision-row" and route != "plan-unbound":
        assert (record / "prompts" / "revise-requirements.md").is_file()
    assert _loaded(record) <= rl.ASK_LOAD_MAX_BYTES
    assert not [w for w in report.get("warnings", ()) if w.startswith("ask records load ")]
    assert {name: (record / name).read_bytes() for name in asks} == written


@pytest.mark.parametrize("route", _ROUTE_NAMES)
def test_asks_alone_over_the_limit_still_stage_and_are_warned(tmp_path: Path, monkeypatch, route: str) -> None:
    monkeypatch.chdir(tmp_path)
    record, params = _repo(tmp_path, route, _SHORT_ROWS)
    written = _write_asks(record, {"ask.md": 15000, "relayed-ask.md": 10000})
    report: dict = {}
    manifest = stage(tmp_path, run_id=_RUN, family_report=report, **params)

    assert manifest.rows
    (warning,) = [w for w in report["warnings"] if w.startswith("ask records load ")]
    assert "ask.md 15000" in warning and "relayed-ask.md 10000" in warning
    assert {name: (record / name).read_bytes() for name in written} == written
