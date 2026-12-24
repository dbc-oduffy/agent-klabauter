"""Per-arm, per-stage byte probe of the composed ask Workflow script, unstaged and staged, printed as JSON.

Fixtures follow the byte tests: hoisting on, runner cap lifted, m_plus via a patched `_known_arm` over a
plan-blitz padded to 279005 bytes, bare-relayed base with both blitz prompts stubbed. `--at-sha SHA` swaps the
four composer modules for their `git show SHA:` copy (cached under scratch/ask-script-bytes/SHA/) so a past
commit's script is measured against today's remaining engine; `--attribute` runs that over every commit since
the last budget set that touched a composer module. Writes nothing outside scratch/ask-script-bytes/.

Trap: only the four modules are swapped, so a commit whose composer needs a sibling module's contemporary
shape (the review roster, a contract constant) fails to import or compose and is reported as an error row, not
a measurement. Old commits are measurable only near HEAD; earlier growth needs the literal-bytes method.
"""

from __future__ import annotations

import bisect
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Optional

_DIR = "coordinator_core/ops/dispatch_emit"
_COMPOSER_MODULES = ("ask_compose", "ask_stage_blocks", "prompt_fragments", "emit")
_BUDGET_SET_SHA = "58090f0776"
# Byte size of the engine-ask script of the halted run whose manifest `manifest_arm` replays; the twin must fit beside it.
HALTED_SCRIPT_BYTES = 450_063
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_BARE_ASK = "Fix: a short engine-ask without context is refused as over the Workflow script cap."
_REPO_ROOT = Path(__file__).resolve().parents[2]
_FUNC_RE = re.compile(r"^[ \t]*(?:async[ \t]+)?function[ \t]+(\w+)[ \t]*\(", re.M)


def _git(*args: str) -> str:
    from coordinator_core.git.run import run_git

    argv = ["--no-optional-locks", "-C", str(_REPO_ROOT), *args]
    done = run_git(argv)
    if done.returncode != 0:
        raise subprocess.CalledProcessError(done.returncode, ["git", *argv], done.stderr)
    return done.stdout


def _install_sha_modules(sha: str) -> None:
    """Serve the `_COMPOSER_MODULES` from `git show sha:<path>`, cached under scratch/ask-script-bytes/<sha>/swapped/.

    A name the sha copy lacks is answered from HEAD's copy of the same module."""
    import importlib.abc
    import importlib.machinery
    import importlib.util

    cache = _REPO_ROOT / "scratch" / "ask-script-bytes" / sha / "swapped"
    cache.mkdir(parents=True, exist_ok=True)
    for mod in _COMPOSER_MODULES:
        if not (cache / f"{mod}.py").exists():
            (cache / f"{mod}.py").write_text(_git("show", f"{sha}:{_DIR}/{mod}.py"), encoding="utf-8", newline="\n")
    root = cache
    prefix = _DIR.replace("/", ".")
    head_dir = _REPO_ROOT / _DIR

    class _Loader(importlib.machinery.SourceFileLoader):
        """Source loader whose module answers a name the sha copy lacks from HEAD's copy of the same module."""

        def exec_module(self, module) -> None:
            super().exec_module(module)
            head_file = head_dir / Path(self.path).relative_to(root)
            if "__getattr__" in vars(module) or not head_file.is_file():
                return
            holder: list = []

            def _from_head(attr: str) -> object:
                if not holder:
                    spec = importlib.util.spec_from_file_location(f"_head_{module.__name__}", head_file)
                    assert spec is not None and spec.loader is not None
                    head = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(head)
                    holder.append(head)
                try:
                    return getattr(holder[0], attr)
                except AttributeError:
                    raise AttributeError(f"module {module.__name__!r} has no attribute {attr!r}") from None

            module.__getattr__ = _from_head  # type: ignore[attr-defined]

    class _Finder(importlib.abc.MetaPathFinder):
        def find_spec(self, name, path=None, target=None) -> "importlib.machinery.ModuleSpec | None":
            if not name.startswith(prefix + ".") or name[len(prefix) + 1 :] not in _COMPOSER_MODULES:
                return None
            file = root / f"{name[len(prefix) + 1 :]}.py"
            return importlib.util.spec_from_file_location(name, file, loader=_Loader(name, str(file)))

    sys.meta_path.insert(0, _Finder())


def _fixture_stack(monkey: "_Patches", plugin_root: Optional[str]) -> None:
    from coordinator_core.ops.dispatch_emit import emit, prompt_fragments

    monkey.setattr(prompt_fragments, "HOIST_ENABLED", True)
    monkey.setenv("CLAUDE_PLUGIN_ROOT", plugin_root or "")
    monkey.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)


class _Patches:
    """Minimal monkeypatch: attribute and env patches undone on `undo()`."""

    def __init__(self) -> None:
        self._undo: list = []

    def setattr(self, obj, name, value) -> None:
        old = getattr(obj, name)
        self._undo.append(lambda: setattr(obj, name, old))
        setattr(obj, name, value)

    def setenv(self, key, value) -> None:
        import os

        old = os.environ.get(key)
        self._undo.append(lambda: os.environ.pop(key, None) if old is None else os.environ.__setitem__(key, old))
        os.environ[key] = value

    def delenv(self, key) -> None:
        import os

        old = os.environ.pop(key, None)
        if old is not None:
            self._undo.append(lambda: os.environ.__setitem__(key, old))

    def undo(self) -> None:
        while self._undo:
            self._undo.pop()()


def _size(text: str) -> int:
    return len(text.encode("utf-8"))


def _template_runs(script: str, top: int = 10) -> dict:
    """Count and bytes of every backtick template literal (the stager never touches these), with the `top` largest."""
    from coordinator_core.ops.dispatch_emit.prompt_fragments import _scan

    spans = [(s, e) for s, e in _scan(script)[1] if script[s] == "`"]
    rows = sorted(((e - s, s) for s, e in spans), reverse=True)
    return {
        "templates": len(spans),
        "bytes": sum(_size(script[s:e]) for s, e in spans),
        "top": [{"chars": n, "head": script[s : s + 80]} for n, s in rows[:top]],
    }


def inline_literal_runs(script: str, wrapped: dict[str, str], top: int = 30) -> list[dict]:
    """The `top` runs of adjacent single-quoted literals (joined by ` + `) left in the script's core, by raw bytes.

    Skips runs inside the planBlitz and roadmapBlitz blocks. `undecodable_escape` marks a run the stager refuses
    for an escape it does not decode; `enclosing_function` is the nearest preceding `function NAME(` line."""
    from coordinator_core.ops.dispatch_emit import ask_stage_budget as asb
    from coordinator_core.ops.dispatch_emit.ask_staged_prompts import decode_literal as _decode
    from coordinator_core.ops.dispatch_emit.prompt_fragments import _scan_literals

    skip: list[tuple[int, int]] = []
    for name in ("planBlitz", "roadmapBlitz"):
        start = script.find(f"async function {name}(")
        if start >= 0 and name in wrapped:
            carried = asb._carried_bytes(script, name, wrapped[name])
            end = start + len(script[start:].encode("utf-8")[:carried].decode("utf-8", errors="ignore"))
            skip.append((start, end))
    spans = [(s, e) for s, e in _scan_literals(script) if script[s] == "'" and not any(a <= s < b for a, b in skip)]
    runs: list[list[tuple[int, int]]] = []
    for span in spans:
        if runs and script[runs[-1][-1][1] : span[0]] == " + ":
            runs[-1].append(span)
        else:
            runs.append([span])
    funcs = [(m.start(), m.group(1)) for m in _FUNC_RE.finditer(script)]
    rows = []
    for run in runs:
        s, e = run[0][0], run[-1][1]
        func = next((n for pos, n in reversed(funcs) if pos < s), None)
        rows.append({
            "bytes": _size(script[s:e]),
            "literals": len(run),
            "head": script[s : s + 80],
            "enclosing_function": func,
            "undecodable_escape": any(_decode(script[a + 1 : b - 1]) is None for a, b in run),
        })
    rows.sort(key=lambda r: (-int(str(r["bytes"])), str(r["head"])))
    return rows[:top]


def inline_literal_totals(script: str, wrapped: dict[str, str]) -> dict:
    """Count and bytes of every inline single-quoted run left in core, by size band, and the bytes the stager cannot decode."""
    rows = inline_literal_runs(script, wrapped, top=10**9)
    bands = {"ge_600": 0, "200_599": 0, "lt_200": 0}
    for r in rows:
        b = int(str(r["bytes"]))
        bands["ge_600" if b >= 600 else "200_599" if b >= 200 else "lt_200"] += b
    return {
        "runs": len(rows),
        "bytes": sum(int(str(r["bytes"])) for r in rows),
        "bytes_by_band": bands,
        "undecodable_escape_bytes": sum(int(str(r["bytes"])) for r in rows if r["undecodable_escape"]),
    }


def _compose_arm(arm: Optional[str], staged: bool, plan_blitz_text: str, patches: _Patches) -> tuple[str, dict]:
    from coordinator_core.ops.dispatch_emit import ask_compose

    if arm:
        patches.setattr(ask_compose, "_known_arm", lambda *_: arm)
    sink: dict = {}
    kw: dict = {"plan_blitz_text": plan_blitz_text} if plan_blitz_text else {}
    if staged:
        kw["staged_out"] = sink
    script = ask_compose.compose_ask_script(
        repo_root=str(_REPO_ROOT), prompt="probe ask", sizing_rel=None,
        run_id="ask-probe-000000", session_id="probe", **kw,
    )
    return script, sink


def measure(literals: bool = True, pad_blitz: int = 0) -> dict:
    """Totals, `asb.stage_bytes` split, staged-sink bytes and bare-relayed base for both arms, unstaged and staged; `ceiling_table` under `ceiling_arms`."""
    from coordinator_core.ops.dispatch_emit import ask_stage_budget as asb
    from coordinator_core.warm.caller_context import resolve_caller_context
    from coordinator_core.ops.dispatch_emit.tests.test_ask_script_byte_headroom import _padded_plan_blitz_text

    plugin_root = resolve_caller_context().plugin_root
    patches = _Patches()
    out: dict = {"cap": 524288, "arms": {}}
    try:
        _fixture_stack(patches, plugin_root)
        padded = _padded_plan_blitz_text()
        out["padded_plan_blitz_bytes"] = _size(padded)
        for arm_key, arm, text in (("bare", None, ""), ("m_plus", "m_plus", padded)):
            wrapped = asb.stage_texts(plan_blitz_text=text or None)
            arm_out: dict = {}
            for shape, staged in (("unstaged", False), ("staged", True)):
                p = _Patches()
                try:
                    script, sink = _compose_arm(arm, staged, text, p)
                except TypeError as exc:
                    if not staged or "staged_out" not in str(exc):
                        raise
                    continue
                finally:
                    p.undo()
                row = {"total": _size(script), "stages": asb.stage_bytes(script, wrapped)}
                if staged:
                    row["sink_files"] = len(sink)
                    row["sink_bytes"] = sum(_size(v) for v in sink.values())
                    if literals and arm_key == "m_plus":
                        row["top_inline_literal_runs"] = inline_literal_runs(script, wrapped)
                        row["inline_literal_totals"] = inline_literal_totals(script, wrapped)
                        row["template_literals"] = _template_runs(script)
                arm_out[shape] = row
            out["arms"][arm_key] = arm_out
        out["production_m_plus"] = production_m_plus(padded)
        out["ceiling_arms"] = ceiling_table(padded, pad_blitz)
        out["ceiling_arms"]["arms"]["standalone_m_plus"] = standalone_m_plus(plugin_root)
        out["twin"] = twin_table(plugin_root)
        out["in_run_commit_split"] = in_run_commit_split(plugin_root)
        out["bare_relayed_base"] = _bare_relayed_base(patches)
        out["budgets"] = {k: dict(v) for k, v in asb.STAGE_BUDGETS.items()}
        out["checks"] = {
            "m_plus_staged_total_le_cap": out["arms"]["m_plus"]["staged"]["total"] <= 524288,
            "bare_relayed_base_le_310000": out["bare_relayed_base"].get("staged", out["bare_relayed_base"]["unstaged"]) <= 310000,
            "stage_budget_failures_staged": {
                arm: asb.budget_failures(arm, out["arms"][arm]["staged"]["stages"]) for arm in ("bare", "m_plus")
            },
            "stage_budget_failures_unstaged": {
                arm: asb.budget_failures(arm, out["arms"][arm]["unstaged"]["stages"]) for arm in ("bare", "m_plus")
            },
        }
    finally:
        patches.undo()
    return out


def production_m_plus(padded: str) -> dict:
    """The m_plus shapes production composes: a known m_plus sizing (parent) and its chain-hop launcher child, both staged.

    Unlike the `_known_arm`-patched unsized fixture, these carry no in-run size stage; the pad is the same 279005 bytes.
    Each row holds the total, the `asb.stage_bytes` split and whether the script is within the cap less 4096."""
    from coordinator_core.ops.dispatch_emit import ask_compose, ask_stage_budget as asb
    from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_script_size_budget import _SIZING_REL, _write_sizing
    from coordinator_core.temp_layout import managed_temp_dir

    wrapped = asb.stage_texts(plan_blitz_text=padded)
    out: dict = {}
    with managed_temp_dir("ask-bytes-probe-m-plus-") as tmp:
        _write_sizing(Path(tmp))
        for name, kw in (("parent", {}), ("chain_child", {"launcher_child": True, "chain_hop": True, "in_run_commit": True})):
            sink: dict = {}
            script = ask_compose.compose_ask_script(
                repo_root=str(tmp), prompt=None, sizing_rel=_SIZING_REL, run_id="run-1", session_id=None,
                script_path="scratch/warp/x.mjs", plan_blitz_text=padded, staged_out=sink, **kw,
            )
            total = _size(script)
            out[name] = {
                "arm": ask_compose._known_arm(str(tmp), _SIZING_REL),
                "total": total,
                "stages": asb.stage_bytes(script, wrapped),
                "within_cap_less_4096": total <= 524288 - 4096,
            }
    return out


_SPLIT_ASK = "ship the exporter and, separately, the dashboard"
_SPLIT_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"
SPLIT_SHAPES = ("production", "literal_text")


def compose_in_run_commit_split(shape: str, plugin_root: Optional[str], patches, cap: int = 10**9) -> str:
    """The in-run-commit split ask (`test_ask_bundle_split_e2e._script`'s relayed prompt, `in_run_commit=True`), runner cap lifted.

    `production`: staged_out sink, hoisting on, installed plan-blitz. `literal_text`: hoisting off, no sink, stubbed
    blitz stage and review kwargs exactly as `_script` composes it, the unhoisted shape the cap-exempt modules compose.
    `patches` takes `setattr`/`setenv` (a `_Patches` or pytest's monkeypatch); box terms are masked as the
    dispatch_emit test conftest masks them, since they are machine-local and would make the size vary per box."""
    from coordinator_core import machine_resolver
    from coordinator_core.bash_guards._heavy_admission_contract import KEY_VITEST_MAX_WORKERS
    from coordinator_core.ops.dispatch_emit import ask_compose, emit, prompt_fragments
    from coordinator_core.ops.dispatch_emit.cli import BOX_TERMS_KEY
    from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW

    real = machine_resolver.registry_get
    masked = {BOX_TERMS_KEY, KEY_VITEST_MAX_WORKERS}
    patches.setattr(machine_resolver, "registry_get", lambda key: None if key in masked else real(key))
    if shape == "production":
        _fixture_stack(patches, plugin_root)
        patches.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", cap)
        return ask_compose.compose_ask_script(
            repo_root=str(_REPO_ROOT), prompt=_SPLIT_ASK, sizing_rel=None, run_id="ask-probe-000000",
            session_id=None, script_path="scratch/warp/x.mjs", ask_source="relayed", in_run_commit=True, staged_out={},
        )
    if shape != "literal_text":
        raise ValueError(f"shape takes one of {SPLIT_SHAPES}, got {shape!r}")
    patches.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
    patches.setattr(prompt_fragments, "HOIST_ENABLED", False)
    patches.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", cap)
    return ask_compose.compose_ask_script(
        repo_root="REPO", prompt=_SPLIT_ASK, sizing_rel=None, run_id="run-split-1", session_id=None,
        wrap_stage=lambda text: (_SPLIT_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub",
        in_run_commit=True, **REVIEW_KW,
    )


def split_components(shape: str, plugin_root: Optional[str], script: str) -> list[tuple[str, int]]:
    """`_body_components` of the split composition: recomposed with the cap one byte under what `script` delivers, so the refusal hands over the ranking."""
    from coordinator_core.ops.dispatch_emit import ask_compose, compose_size

    seen: list[tuple[str, int]] = []

    def _grab(_total: int, _cap: int, components) -> str:
        seen.extend(components)
        return "captured"

    p = _Patches()
    try:
        p.setattr(compose_size, "cap_refusal", _grab)
        try:
            compose_in_run_commit_split(shape, plugin_root, p, cap=_size(ask_compose.deliver_script(script)) - 1)
        except ask_compose.AskComposeRefused:
            pass
    finally:
        p.undo()
    return seen


def in_run_commit_split(plugin_root: Optional[str], top: int = 5) -> dict:
    """Total and margins of the `in_run_commit_split` arm in both shapes; the literal-text row also ranks its `_body_components`.

    `margin_under_ceiling` reads `ASK_SCRIPT_CEILING_BYTES`; `margin_under_cap` reads `emit._WORKFLOW_SCRIPT_BYTE_CAP`."""
    from coordinator_core.ops.dispatch_emit import emit
    from coordinator_core.ops.dispatch_emit.compose_size import ASK_SCRIPT_CEILING_BYTES as ceiling

    runner_cap = emit._WORKFLOW_SCRIPT_BYTE_CAP
    out: dict = {}
    for shape in SPLIT_SHAPES:
        p = _Patches()
        try:
            script = compose_in_run_commit_split(shape, plugin_root, p)
        finally:
            p.undo()
        total = _size(script)
        row = {"total": total, "ceiling": ceiling, "margin_under_ceiling": ceiling - total, "margin_under_cap": runner_cap - total}
        if shape == "literal_text":
            row["components"] = [{"name": n, "bytes": b} for n, b in split_components(shape, plugin_root, script)[:top]]
        out[shape] = row
    return out


def repeated_lines(script: str, min_bytes: int = 40, top: int = 20) -> list[dict]:
    """Whole script lines of at least `min_bytes` (stripped) that occur more than once. Rows: `{bytes, count, saved, head}`, by `saved` (`bytes * (count - 1)`)."""
    counts: dict[str, int] = {}
    for line in script.split("\n"):
        text = line.strip()
        if _size(text) >= min_bytes:
            counts[text] = counts.get(text, 0) + 1
    rows = [
        {"bytes": _size(t), "count": n, "saved": _size(t) * (n - 1), "head": t[:80]}
        for t, n in counts.items()
        if n > 1
    ]
    rows.sort(key=lambda r: (-r["saved"], r["head"]))
    return rows[:top]


def literal_split(top: int = 10) -> dict:
    """The unhoisted, unstaged in-run-commit split ask exactly as `test_ask_script_byte_headroom` composes it.

    Composed under the suite's quarantine: no ambient `CLAUDE_PLUGIN_ROOT` or `COORDINATOR_SETTINGS_HOME`, and `HOME` a
    fresh dir holding only a legacy `.coordinator-claude-settings` (no `.agent-coordinator-settings`), so the roadmap arm stays unembedded and the settings
    path text matches the test. `total` equals the test's `in-run-commit split (literal_text) bytes` to within the
    length of the throwaway home path the script quotes in its example-retrieval-repo degraded line.
    Returns `{total, components, repeated_blocks, repeated_lines}`."""
    from coordinator_core.temp_layout import managed_temp_dir

    def _quarantine(p: "_Patches", home: Path) -> None:
        (home / ".coordinator-claude-settings" / "machine-local").mkdir(parents=True, exist_ok=True)
        for name in ("CLAUDE_PLUGIN_ROOT", "COORDINATOR_SETTINGS_HOME", "HOMEDRIVE", "HOMEPATH"):
            p.delenv(name)
        p.setenv("HOME", str(home))
        p.setenv("USERPROFILE", str(home))

    with managed_temp_dir("ask-bytes-probe-literal-") as home:
        p = _Patches()
        try:
            _quarantine(p, home)
            script = compose_in_run_commit_split("literal_text", None, p)
            total = _size(script)
            repeats = {"repeated_blocks": repeated_blocks(script, min_bytes=128, top=top), "repeated_lines": repeated_lines(script, top=top)}
        finally:
            p.undo()
        p = _Patches()
        try:
            _quarantine(p, home)
            components = split_components("literal_text", None, script)
        finally:
            p.undo()
    ranked = sorted(dict.fromkeys(components), key=lambda nb: -nb[1])[:top]
    return {"total": total, "components": [{"name": n, "bytes": b} for n, b in ranked], **repeats}


def _margin_row(total: int, ceiling: int) -> dict:
    return {"total": total, "ceiling": ceiling, "margin": ceiling - total, "within_ceiling": total <= ceiling}


def _m_plus_parent_total(tmp: Path, text: str, **kw) -> int:
    from coordinator_core.ops.dispatch_emit import ask_compose
    from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_script_size_budget import _SIZING_REL

    script = ask_compose.compose_ask_script(
        repo_root=str(tmp), prompt=None, sizing_rel=_SIZING_REL, run_id="run-1", session_id=None,
        script_path="scratch/warp/x.mjs", plan_blitz_text=text, staged_out={}, **kw,
    )
    return _size(script)


def ceiling_table(padded: str, pad_blitz: int = 0) -> dict:
    """Total, ceiling and margin of every production arm, staged and hoisted: bare, relayed, m_plus parent, chain-hop child, m_plus with an EM brief.

    The m_plus shapes compose as `test_m_plus_production_shapes_under_cap.staged_m_plus` does. A nonzero `pad_blitz`
    appends that many bytes to the installed plan-blitz text as a template literal (the asset's dominant prose form;
    a single-quoted pad would stage by construction) and reports the m_plus parent's delta over the installed text."""
    from coordinator_core.ops.dispatch_emit import ask_compose
    from coordinator_core.ops.dispatch_emit.ask_brief import EmBrief
    from coordinator_core.ops.dispatch_emit.compose_size import ASK_SCRIPT_CEILING_BYTES as ceiling
    from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_script_size_budget import _write_sizing
    from coordinator_core.temp_layout import managed_temp_dir

    arms: dict = {}
    p = _Patches()
    try:
        script, _ = _compose_arm(None, True, "", p)
        arms["bare"] = _margin_row(_size(script), ceiling)
        sink: dict = {}
        script = ask_compose.compose_ask_script(
            repo_root=str(_REPO_ROOT), prompt=_BARE_ASK, sizing_rel=None, run_id="ask-probe-000000", session_id=None,
            ask_source="relayed", staged_out=sink,
        )
        arms["relayed"] = _margin_row(_size(script), ceiling)
    finally:
        p.undo()
    shapes = (
        ("m_plus_parent", {}),
        ("m_plus_chain_child", {"launcher_child": True, "chain_hop": True, "in_run_commit": True}),
        ("m_plus_em_brief", {"em_brief": EmBrief(text="Frame: probe brief", source="inline", context=())}),
    )
    out: dict = {"ceiling": ceiling, "arms": arms}
    with managed_temp_dir("ask-bytes-probe-ceiling-") as tmp:
        _write_sizing(Path(tmp))
        for name, kw in shapes:
            arms[name] = _margin_row(_m_plus_parent_total(Path(tmp), padded, **kw), ceiling)
        if pad_blitz > 0:
            from coordinator_core.ops.dispatch_emit.ask_plan_blitz import load_plan_blitz_text

            installed = load_plan_blitz_text()
            more = installed + "\nconst __pad_more = `" + "x" * max(pad_blitz - 24, 0) + "`;\n"
            base_total = _m_plus_parent_total(Path(tmp), installed)
            grown = _m_plus_parent_total(Path(tmp), more)
            out["pad_blitz"] = {
                "bytes": _size(more) - _size(installed), "m_plus_parent_base": base_total,
                "m_plus_parent_padded": grown, "delta": grown - base_total, "margin": ceiling - grown,
            }
    return out


REFIRE_PRIOR_RUN_IDS = tuple(f"warp-2026-11-24-probe-run-{i}-20261125T0000{i:02d}-aaaaaa" for i in range(4))


def refire_notes(count: int) -> list[dict]:
    """`count` live carried revise notes of ~700 bytes each, pairwise distinct (the hoister dedupes identical prose), as `run_notes.entries` shapes them."""
    return [
        {
            "id": f"N{i + 1}", "note": f"Note {i}: " + " ".join(f"w{(i * 7919 + j * 104729) % 99991}" for j in range(100)),
            "at": "2026-11-25T21:00:09Z", "run": f"probe-run-{i % 4}", "retracted": None,
        }
        for i in range(count)
    ]


def seed_halted_run(root: Path, run_id: str, notes: list[dict]) -> None:
    """Write `notes` as `run_id`'s record-dir notes file under `root`, the state a resume of that run reads."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.requirements_ledger import NOTES_FILE

    target = record_dir(root, run_id) / NOTES_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("".join(json.dumps({"note": n["note"], "at": n["at"]}) + "\n" for n in notes), encoding="utf-8", newline="\n")


def refire_table(padded: str, counts: tuple[int, ...] = (1, 24)) -> dict:
    """The m_plus refire resume script (chain-hop launcher child, in-run commit, 4 prior run ids) at each carried-note count.

    Each row is a `_margin_row` plus `notes`; `per_note_delta` is the mean growth per note between the first and last count."""
    from coordinator_core.ops.dispatch_emit import ask_compose
    from coordinator_core.ops.dispatch_emit.compose_size import ASK_SCRIPT_CEILING_BYTES as ceiling
    from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_script_size_budget import _write_sizing
    from coordinator_core.temp_layout import managed_temp_dir

    out: dict = {"ceiling": ceiling, "arms": {}}
    with managed_temp_dir("ask-bytes-probe-refire-") as tmp:
        _write_sizing(Path(tmp))
        for n in counts:
            total = _m_plus_parent_total(
                Path(tmp), padded, launcher_child=True, chain_hop=True, in_run_commit=True,
                carried_notes=refire_notes(n), prior_run_ids=REFIRE_PRIOR_RUN_IDS, restore_evicted_run=True,
            )
            out["arms"][f"m_plus_refire_{n}_notes"] = {**_margin_row(total, ceiling), "notes": n}
    lo, hi = counts[0], counts[-1]
    if hi > lo:
        a, b = out["arms"][f"m_plus_refire_{lo}_notes"], out["arms"][f"m_plus_refire_{hi}_notes"]
        out["per_note_delta"] = (b["total"] - a["total"]) / (hi - lo)
    return out


def _bare_relayed_base(patches: _Patches) -> dict:
    """Bare relayed ask with both blitz prompts stubbed over an empty repo root, as `_base_bytes` in the size-budget test."""
    from coordinator_core import machine_resolver
    from coordinator_core.bash_guards._heavy_admission_contract import KEY_VITEST_MAX_WORKERS
    from coordinator_core.ops.dispatch_emit import ask_compose
    from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_raw_script_under_cap import _STUB_BLITZ, _STUB_ROADMAP
    from coordinator_core.temp_layout import managed_temp_dir

    real = machine_resolver.registry_get
    patches.setattr(
        machine_resolver, "registry_get", lambda key: 4 if key == KEY_VITEST_MAX_WORKERS else real(key)
    )
    out = {}
    with managed_temp_dir("ask-bytes-probe-") as tmp:
        for shape, kw in (("unstaged", {}), ("staged", {"staged_out": {}})):
            try:
                script = ask_compose.compose_ask_script(
                    repo_root=str(tmp), session_id=None, script_path="scratch/warp/x.mjs", prompt=_BARE_ASK,
                    sizing_rel=None, run_id="run-1", ask_source="relayed", **kw, **_STUB_BLITZ, **_STUB_ROADMAP,
                )
            except TypeError as exc:
                if not kw or "staged_out" not in str(exc):
                    raise
                continue
            out[shape] = _size(script)
    return out


STANDALONE_M_PLUS_REFERENCE_BYTES = 522971
STANDALONE_REFIRE_NOTES = 4
STANDALONE_BRIEF_REPEATS = 100
TWIN_RUN_ID = "warp-2026-11-28-executor-leg-routing-and-deferred-emit-error-surfacing-b8ceb0-20261130T162724-804bc3"
TWIN_PLAN_REL = "docs/plans/2026-11/2026-11-30-twin-fixture.md"
TWIN_SIZING_REL = "state/sizings/2026-11/2026-11-30-twin-fixture.yaml"
TWIN_SHAPES: dict[str, tuple[int, int, int]] = {"e56ee1": (4, 22_000, 537222), "c3fbf1": (7, 35_000, 549486)}
_TWIN_ROWS = 8
_TWIN_OVER_CAP = re.compile(r"twin is (\d+) bytes")


def _mask_box_terms(patches) -> None:
    """Mask the machine-local box terms, as the dispatch_emit test conftest does, so a size never varies per box."""
    from coordinator_core import machine_resolver
    from coordinator_core.bash_guards._heavy_admission_contract import KEY_VITEST_MAX_WORKERS
    from coordinator_core.ops.dispatch_emit.cli import BOX_TERMS_KEY

    real = machine_resolver.registry_get
    masked = {BOX_TERMS_KEY, KEY_VITEST_MAX_WORKERS}
    patches.setattr(machine_resolver, "registry_get", lambda key: None if key in masked else real(key))


def _isolate_machine_local(patches, home: Path) -> None:
    """Point the settings home's machine-local dir at `home`, so the measured run's tokens and live-run index never reach the real engine-records."""
    from coordinator_core import _settings_home

    patches.setattr(_settings_home, "machine_local_dir", lambda: home)


def _emit_kwargs() -> dict:
    """The `compose_ask_script` inputs `dispatch.emit` adds over a bare call: review roster and schemas, agent host, in-run commit, a refire's carried notes."""
    from coordinator_core.ops.dispatch_emit import emit
    from coordinator_core.ops.dispatch_emit.ask_brief import EmBrief
    from coordinator_core.ops.dispatch_emit.emission_receipt import _load_review_inputs
    from coordinator_core.ops.review_mint.roster import EMIT_ROUTE_PLAN

    roster, schemas = _load_review_inputs(EMIT_ROUTE_PLAN)
    host = emit.resolve_agent_type_host(
        coordinator_agent_type_host=os.environ.get("COORDINATOR_AGENT_TYPE_HOST"),
        claude_plugin_root=os.environ.get("CLAUDE_PLUGIN_ROOT"),
    )
    return {
        "review_roster_fragment": roster, "review_stage_schemas": schemas, "agent_type_host": host,
        "in_run_commit": True, "ask_source": "pm", "restore_evicted_run": True,
        "carried_notes": refire_notes(STANDALONE_REFIRE_NOTES), "prior_run_ids": REFIRE_PRIOR_RUN_IDS[:1],
        "em_brief": EmBrief(text="Frame: probe brief. " * STANDALONE_BRIEF_REPEATS, source="inline", context=()),
    }


def standalone_m_plus(plugin_root: Optional[str]) -> dict:
    """The b8ceb0 base: a standalone m_plus ask (no launcher child) composed with `dispatch.emit`'s inputs, as written to disk.

    Bytes are those of `deliver_script(script)`, the text production writes, with the repo root counted at the reference length.
    `delta_from_reference` is the gap to `STANDALONE_M_PLUS_REFERENCE_BYTES`, the pre-reduction on-disk b8ceb0 script; negative is the saving."""
    from coordinator_core.ops.dispatch_emit import ask_compose
    from coordinator_core.ops.dispatch_emit.ask_staged_prompts import deliver_script
    from coordinator_core.ops.dispatch_emit.compose_size import ASK_SCRIPT_CEILING_BYTES as ceiling
    from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_script_size_budget import _SIZING_REL, _measured, _write_sizing
    from coordinator_core.temp_layout import managed_temp_dir

    p = _Patches()
    try:
        _fixture_stack(p, plugin_root)
        _mask_box_terms(p)
        with managed_temp_dir("ask-bytes-probe-standalone-") as tmp:
            root = Path(tmp)
            _isolate_machine_local(p, root / ".machine-local")
            _write_sizing(root)
            script = ask_compose.compose_ask_script(
                repo_root=str(root), prompt=None, sizing_rel=_SIZING_REL, run_id=TWIN_RUN_ID, session_id=None,
                script_path=f"scratch/warp/{TWIN_RUN_ID}.workflow.mjs", staged_out={}, **_emit_kwargs(),
            )
            total = _measured(deliver_script(script), root)
    finally:
        p.undo()
    return {
        **_margin_row(total, ceiling), "reference_bytes": STANDALONE_M_PLUS_REFERENCE_BYTES,
        "delta_from_reference": total - STANDALONE_M_PLUS_REFERENCE_BYTES,
    }


def _twin_plan(root: Path, per_row: int) -> None:
    """A plan of `_TWIN_ROWS` rows, each writing `per_row` module and test pairs: the writes drive the manifest's size."""
    rows = []
    for i in range(_TWIN_ROWS):
        writes = [
            path for j in range(per_row) for path in (
                f"coordinator_core/ops/dispatch_emit/stage_{j}/module_{i}_{j}.py",
                f"coordinator_core/ops/dispatch_emit/stage_{j}/tests/test_module_{i}_{j}.py",
            )
        ]
        listed = "".join(f"    - {w}\n" for w in writes)
        rows.append(
            f"- id: C{i}\n  title: t{i}\n  change_kind: script-edit\n  surface: {writes[0]}\n  writes:\n{listed}"
            f"  body: |\n    row body.\n"
        )
    path = root / TWIN_PLAN_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "---\ntitle: p\ndeliverable_id: dlv-twin-abc123\n---\n\n# p\n\nprose\n\n## Tasks\n\n"
        f"```yaml plan-tasks\n{''.join(rows)}```\n",
        encoding="utf-8", newline="\n",
    )
    sizing = {
        "schema": "sizing-object", "intent": "bound the twin", "estimate": {"tshirt": "M", "provisional": True},
        "route": "plan", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "bound the twin"}], "interaction_mode": "pm",
        "deliverable_id": "dlv-twin-abc123", "plan": TWIN_PLAN_REL,
        "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-11-24", "mode": "pm"}},
    }
    import yaml

    target = root / TWIN_SIZING_REL
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(yaml.safe_dump(sizing, sort_keys=False), encoding="utf-8")


def staged_twin(shape: str, plugin_root: Optional[str]) -> dict:
    """Base, manifest and twin bytes of the launcher-child refire arm for a `TWIN_SHAPES` manifest, the twin left by `dispatch.ask_stage`.

    The child script is composed with `dispatch.emit`'s inputs, bound, and written to `scratch/warp/<run>.workflow.mjs`
    of a temp root; the installed plan-blitz is used and `ask_stage` runs under the real runner cap. The twin is
    left by the production `ask_stage._handler` at the unlifted `reply_sidecar.READER_MAX_BYTES`: a twin the engine
    refuses as over the cap is read from the refusal text (`refused: true`). `ValueError` when the manifest falls
    under the shape's minimum, so a fixture that stops reproducing the shape fails loudly."""
    from coordinator_core.ops.dispatch_emit import ask_compose, ask_stage
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.ask_staged_prompts import deliver_script
    from coordinator_core.ops.dispatch_emit.compose_size import ASK_SCRIPT_CEILING_BYTES as ceiling
    from coordinator_core.ops.dispatch_emit.nested_run_contract import STAGED_TWIN_OVER_CAP_HEAD
    from coordinator_core.temp_layout import managed_temp_dir

    per_row, min_manifest, refused_at = TWIN_SHAPES[shape]
    p = _Patches()
    try:
        _fixture_stack(p, plugin_root)
        _mask_box_terms(p)
        with managed_temp_dir("ask-bytes-probe-twin-") as tmp:
            root = Path(tmp)
            _isolate_machine_local(p, root / ".machine-local")
            (root / ".git").mkdir()
            _twin_plan(root, per_row)
            rd = record_dir(root, TWIN_RUN_ID)
            rd.mkdir(parents=True, exist_ok=True)
            (rd / "run.json").write_text(json.dumps({"sizing_rel": TWIN_SIZING_REL}), encoding="utf-8")
            script = ask_compose.compose_ask_script(
                repo_root=root.as_posix(), prompt=None, sizing_rel=TWIN_SIZING_REL, run_id=TWIN_RUN_ID, session_id=None,
                script_path=f"scratch/warp/{TWIN_RUN_ID}.workflow.mjs", staged_out={},
                launcher_child=True, chain_hop=True, **_emit_kwargs(),
            )
            body = deliver_script(script)
            out = root / "scratch" / "warp" / f"{TWIN_RUN_ID}.workflow.mjs"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(body, encoding="utf-8", newline="\n")
            from coordinator_core.ops.dispatch_emit import emit

            p.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 524288)
            reply = ask_stage._handler({"run_id": TWIN_RUN_ID, "sizing_path": TWIN_SIZING_REL}, repo_root=root)
            manifest_bytes = (rd / "manifest.json").stat().st_size
            error = reply.get("error")
            if error is None:
                twin_bytes, refused = (root / reply["twin_path"]).stat().st_size, False
            elif STAGED_TWIN_OVER_CAP_HEAD in error and (m := _TWIN_OVER_CAP.search(error)):
                twin_bytes, refused = int(m.group(1)), True
            else:
                raise RuntimeError(f"ask_stage refused the twin fixture: {error}")
    finally:
        p.undo()
    if manifest_bytes < min_manifest:
        raise ValueError(f"{shape}: manifest is {manifest_bytes} bytes, under the shape's {min_manifest}")
    return {
        **_margin_row(twin_bytes, ceiling), "shape": shape, "base_bytes": _size(body), "manifest_bytes": manifest_bytes,
        "refused": refused, "margin_under_cap": 524288 - twin_bytes, "refused_at_on_disk": refused_at,
    }


def twin_table(plugin_root: Optional[str]) -> dict:
    """`staged_twin` for every `TWIN_SHAPES` manifest, keyed by shape."""
    return {shape: staged_twin(shape, plugin_root) for shape in TWIN_SHAPES}


def _commits() -> list[str]:
    paths = [f"{_DIR}/{m}.py" for m in _COMPOSER_MODULES]
    return _git("log", "--reverse", "--format=%h", f"{_BUDGET_SET_SHA}..HEAD", "--", *paths).split()


def literal_delta() -> list[dict]:
    """Per commit since the budget-set commit, bytes of quoted-string source lines added and removed in the composer modules.

    One `git log -p -U0` spawn. A source-side proxy for script growth where `--at-sha` cannot import the commit:
    a quoted line is counted whole, so it over-counts code that carries a literal and misses template text."""
    paths = [f"{_DIR}/{m}.py" for m in _COMPOSER_MODULES]
    text = _git("log", "-p", "-U0", "--no-color", "--format=@@COMMIT %h", f"{_BUDGET_SET_SHA}..HEAD", "--", *paths)
    rows: list[dict] = []
    for chunk in text.split("@@COMMIT ")[1:]:
        sha, _, body = chunk.partition("\n")
        by_file: dict[str, dict[str, int]] = {}
        current = ""
        for line in body.splitlines():
            if line.startswith("+++ b/"):
                current = line[6:].rsplit("/", 1)[-1]
            elif line.startswith(("+", "-")) and not line.startswith(("+++", "---")) and ("'" in line or '"' in line):
                per = by_file.setdefault(current, {"added": 0, "removed": 0})
                per["added" if line[0] == "+" else "removed"] += _size(line[1:]) + 1
        added = sum(p["added"] for p in by_file.values())
        removed = sum(p["removed"] for p in by_file.values())
        rows.append({"sha": sha.strip(), "added": added, "removed": removed, "net": added - removed, "by_file": by_file})
    return rows


def attribute() -> dict:
    """Probe the script at the budget-set commit and each commit since that touched a composer module; rows carry deltas."""
    shas = [_BUDGET_SET_SHA, *_commits()]
    rows, prev = [], None
    for sha in shas:
        proc = subprocess.run(
            [sys.executable, "-m", "coordinator_core.benchmarks.ask_script_bytes_probe", "--at-sha", sha, "--no-literals"],
            capture_output=True, text=True, encoding="utf-8", cwd=str(_REPO_ROOT), creationflags=_NO_WINDOW,
        )
        try:
            m = json.loads(proc.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            rows.append({"sha": sha, "error": (proc.stderr or proc.stdout)[-300:]})
            continue
        cur = {
            "bare_core_unstaged": m["arms"]["bare"]["unstaged"]["stages"]["core"],
            "bare_core_staged": m["arms"]["bare"]["staged"]["stages"]["core"],
            "m_plus_core_unstaged": m["arms"]["m_plus"]["unstaged"]["stages"]["core"],
            "m_plus_core_staged": m["arms"]["m_plus"]["staged"]["stages"]["core"],
            "m_plus_planBlitz": m["arms"]["m_plus"]["unstaged"]["stages"]["planBlitz"],
            "bare_roadmapBlitz": m["arms"]["bare"]["unstaged"]["stages"]["roadmapBlitz"],
            "m_plus_total_staged": m["arms"]["m_plus"]["staged"]["total"],
            "bare_relayed_base": m["bare_relayed_base"]["unstaged"],
        }
        row = {"sha": sha, **cur}
        if prev:
            row["delta"] = {k: cur[k] - prev[k] for k in cur}
        prev = cur
        rows.append(row)
    return {"base_sha": _BUDGET_SET_SHA, "rows": rows}


FRESH_L_WRITES = tuple(f"pkg/mod_{i}.py" for i in range(5))
_FRESH_L_SIZING_REL = "state/sizings/2026-12/fresh-l-plan-probe.yaml"


def fresh_l_plan(writes: tuple[str, ...] = FRESH_L_WRITES, notes: int = 0, plugin_root: Optional[str] = None) -> dict:
    """A fresh (or, with `notes`, refire) engine-ask compose of a size L, route plan sizing at default arguments.

    Hoisting on, the real runner cap, a staged-prompt sink. `total` is the delivered script (`deliver_script` of the returned one), `margin` its room under
    `ASK_SCRIPT_CEILING_BYTES`. `other_body_lines` is the pooled body-line component of the same compose at the default
    staging floor, measured by recomposing one byte under `total` with the overflow tier off so the refusal ranks it."""
    from coordinator_core.ops.dispatch_emit import ask_compose, ask_plan_blitz, ask_roadmap, compose_size, emit
    from coordinator_core.ops.dispatch_emit.compose_size import ASK_SCRIPT_CEILING_BYTES as ceiling
    from coordinator_core.ops.dispatch_emit.ask_staged_prompts import deliver_script
    from coordinator_core.ops.dispatch_emit.emission_receipt import _load_review_inputs
    from coordinator_core.temp_layout import managed_temp_dir
    from coordinator_core.warm.caller_context import resolve_caller_context

    import yaml

    plugin_root = plugin_root or resolve_caller_context().plugin_root
    fragment, schemas = _load_review_inputs("plan")
    assets = dict(
        plan_blitz_text=ask_plan_blitz.load_plan_blitz_text(plugin_root), roadmap_blitz_text=ask_roadmap.load_roadmap_blitz_text(plugin_root),
        review_roster_fragment=fragment, review_stage_schemas=schemas,
    )
    state = (
        dict(carried_notes=refire_notes(notes), prior_run_ids=REFIRE_PRIOR_RUN_IDS[:1], restore_evicted_run=True) if notes else {}
    )
    out: dict = {"ceiling": ceiling, "writes": len(writes), "notes": notes}
    with managed_temp_dir("ask-bytes-probe-fresh-l-") as tmp:
        sizing = Path(tmp) / _FRESH_L_SIZING_REL
        sizing.parent.mkdir(parents=True, exist_ok=True)
        sizing.write_text(
            yaml.safe_dump({"estimate": {"tshirt": "L"}, "route": "plan", "status": "routed", "intent": "fresh size L probe"}),
            encoding="utf-8",
        )

        def compose(cap: int) -> str:
            p = _Patches()
            try:
                _fixture_stack(p, plugin_root)
                p.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", cap)
                return ask_compose.compose_ask_script(
                    repo_root=Path(tmp).as_posix(), prompt=None, sizing_rel=_FRESH_L_SIZING_REL, run_id="run-fresh-l-1",
                    session_id=None, script_path="scratch/warp/x.mjs", in_run_commit=True, writes=list(writes), staged_out={},
                    **state, **assets,
                )
            finally:
                p.undo()

        total = _size(deliver_script(compose(emit._WORKFLOW_SCRIPT_BYTE_CAP)))
        out.update(total=total, margin=ceiling - total, within_ceiling=total <= ceiling)
        seen: list[tuple[str, int]] = []
        p = _Patches()
        try:
            p.setattr(ask_compose, "_OVERFLOW_STAGE_FLOORS", ())
            p.setattr(compose_size, "cap_refusal", lambda _t, _c, components: seen.extend(components) or "captured")
            try:
                compose(total - 1)
            except ask_compose.AskComposeRefused:
                pass
        finally:
            p.undo()
        out["components"] = [{"name": n, "bytes": b} for n, b in seen[:5]]
        out["other_body_lines"] = next((b for n, b in seen if n == "other body lines"), None)
    return out


def plan_size_arm(plan_bytes: int, rows: int) -> dict:
    """Bytes of the engine-ask script and of the plan-route script composed over a synthetic `rows`-row plan of `plan_bytes`."""
    from coordinator_core.ops.dispatch_emit import ask_compose, ask_plan_blitz, ask_roadmap, emit
    from coordinator_core.ops.dispatch_emit.tests._size_l_plan import SIZING_REL, build_size_l_plan
    from coordinator_core.temp_layout import managed_temp_dir
    from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
    from coordinator_core.warm.caller_context import resolve_caller_context

    plugin_root = resolve_caller_context().plugin_root
    out: dict = {"plan_bytes": plan_bytes, "rows": rows}
    with managed_temp_dir("ask-script-plan-size-") as tmp:
        root, plan_rel, run_id = build_size_l_plan(Path(tmp), rows=rows, plan_bytes=plan_bytes)
        out["plan_file_bytes"] = (root / plan_rel).stat().st_size
        try:
            ask = ask_compose.compose_ask_script(
                repo_root=str(root), prompt=None, sizing_rel=SIZING_REL, run_id=run_id, session_id=None, script_path="x.mjs",
                plan_blitz_text=ask_plan_blitz.load_plan_blitz_text(plugin_root),
                roadmap_blitz_text=ask_roadmap.load_roadmap_blitz_text(plugin_root),
            )
            out["ask_script"] = _size(ask)
        except Exception as exc:
            out["ask_script_error"] = str(exc)[:200]
        out["plan_route_script"] = _size(emit.emit_script(root / plan_rel, repo_root=root, **REVIEW_KW))
    return out


def manifest_arm(manifest: Path) -> dict:
    """Twin bytes (or the over-cap refusal) from staging `manifest` (a `.json` or `.json.gz` run manifest) beside a script of the halted run's size (`HALTED_SCRIPT_BYTES`)."""
    import gzip
    from coordinator_core.ops.dispatch_emit import nested_run_contract as nrc
    from coordinator_core.ops.dispatch_emit import reply_sidecar
    from coordinator_core.temp_layout import managed_temp_dir

    raw = manifest.read_bytes()
    if manifest.suffix == ".gz":
        raw = gzip.decompress(raw)
    run_id = "warp-2026-12-01-probe-aaaaaa-20261201T000000-bbbbbb"
    rel = f"state/warp/{run_id}/manifest.json"
    out: dict = {"manifest_bytes": len(raw)}
    with managed_temp_dir("ask-script-manifest-") as tmp:
        root = Path(tmp)
        script = root / "scratch" / "warp" / f"{run_id}.workflow.mjs"
        script.parent.mkdir(parents=True)
        filler = "".join(f"// {n:06d} " + "x" * 80 + "\n" for n in range(HALTED_SCRIPT_BYTES // 90))
        script.write_text(f"export const meta = {{ name: 'x' }}\n{filler}{nrc.STAGED_INLINE_SLOT}\nreturn 1;\n", encoding="utf-8")
        (root / rel).parent.mkdir(parents=True)
        (root / rel).write_bytes(raw)
        try:
            twin_rel = reply_sidecar._ensure_twin(root, rel, raw)
        except reply_sidecar.StagedTwinOverCapError as exc:
            out["refused"] = str(exc)
            return out
        readers = sorted((root / reply_sidecar.READER_ROOT).glob("*.js")) if (root / reply_sidecar.READER_ROOT).is_dir() else []
        out["twin"] = (root / twin_rel).stat().st_size if twin_rel else None
        out["part_readers"] = [p.stat().st_size for p in readers]
    return out


OBJECTIVE_ARMS = ("xs", "s", "m_plus")
ALL_SHAPE_NAMES = (
    "bare", "raw_blitz", "split_production", "research_belt", "plan_blitz_ready_restage", "in_run_commit_unstaged",
    *(f"objective_{a}" for a in OBJECTIVE_ARMS), *(f"objective_{a}_hoisted" for a in OBJECTIVE_ARMS),
)


def all_shape_bytes(plugin_root: Optional[str] = None, names: Optional[tuple] = None, ranking: bool = True) -> dict:
    """Byte size of every ask composition shape, runner cap lifted and hoisting on: {shapes, components, max_bytes, ceiling, margin}.

    `components[shape]` ranks that shape's `_body_components` largest first, as {name, bytes} rows.

    Shapes: the bare ask, raw plus a 279KB blitz, the in-run-commit split (production), the bare ask with two
    research-belt providers, and objective legs for `OBJECTIVE_ARMS` via `_reacher_leg_probe.compose_cell`:
    `objective_<arm>` unhoisted, the literal-text shape the composer tests compose, and `objective_<arm>_hoisted`.
    Every shape composes with a `staged_out` sink, as `dispatch.emit` always does; the split reuses
    `compose_in_run_commit_split` and carries its own. `margin` is the ceiling less `max_bytes`.

    `names` limits the run to those shapes; `ranking=False` skips the per-shape recompose that fills `components`."""
    from coordinator_core.ops.dispatch_emit import ask_compose, prompt_fragments
    from coordinator_core.ops.dispatch_emit.compose_size import ASK_SCRIPT_CEILING_BYTES as ceiling
    from coordinator_core.ops.dispatch_emit.tests._reacher_leg_probe import compose_cell
    from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_objective_legs import _OBJ
    from coordinator_core.ops.dispatch_emit.tests.test_ask_script_byte_headroom import _padded_plan_blitz_text

    if plugin_root is None:
        from coordinator_core.subagent_sandbox.provision_report import resolve_plugin_root

        plugin_root = resolve_plugin_root()

    def _bare(text: str = "") -> str:
        kw: dict = {"plan_blitz_text": text} if text else {}
        return ask_compose.compose_ask_script(
            repo_root=str(_REPO_ROOT), prompt="probe ask", sizing_rel=None, run_id="ask-probe-000000",
            session_id="probe", script_path="scratch/warp/x.mjs", staged_out={}, **kw,
        )

    def _research_belt(p: _Patches) -> str:
        providers = [
            {"plugin": n, "agent_type": f"{n}:worker", "model": "sonnet", "min_sizing": "M",
             "research_items_any_size": False, "any_size": False, "missing": False}
            for n in ("alpha-plug", "beta-plug")
        ]
        p.setattr(ask_compose, "_resolve_belts", lambda *_a, **_k: (providers, providers, []))
        return _bare()

    def _objective(p: _Patches, arm: str, hoisted: bool) -> str:
        p.setattr(prompt_fragments, "HOIST_ENABLED", hoisted)
        return compose_cell(p, arm, objective=_OBJ, staged_out={})

    def _in_run_commit_unstaged(p: _Patches, cap: int) -> str:
        from coordinator_core.ops.dispatch_emit import emit
        from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW

        _mask_box_terms(p)
        p.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", cap)
        return ask_compose.compose_ask_script(
            repo_root="REPO", prompt=_SPLIT_ASK, sizing_rel=None, run_id="run-split-1", session_id=None,
            wrap_stage=lambda text: (_SPLIT_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub",
            in_run_commit=True, **REVIEW_KW,
        )

    builders = {
        "bare": lambda p, cap: _bare(),
        "in_run_commit_unstaged": _in_run_commit_unstaged,
        "raw_blitz": lambda p, cap: _bare(_padded_plan_blitz_text()),
        "split_production": lambda p, cap: compose_in_run_commit_split("production", plugin_root, p, cap=cap),
        "research_belt": lambda p, cap: _research_belt(p),
        "plan_blitz_ready_restage": lambda p, cap: compose_ready_restage(p, cap=cap, staged_out={}),
        **{f"objective_{a}": (lambda p, cap, a=a: _objective(p, a, False)) for a in OBJECTIVE_ARMS},
        **{f"objective_{a}_hoisted": (lambda p, cap, a=a: _objective(p, a, True)) for a in OBJECTIVE_ARMS},
    }

    def _ranking(name: str, total: int) -> list[dict]:
        """`_body_components` of shape `name`, recomposed with the cap one byte under `total` and the refusal captured; [] when no refusal fires."""
        from coordinator_core.ops.dispatch_emit import compose_size, emit

        seen: list[tuple[str, int]] = []
        p = _Patches()
        try:
            _fixture_stack(p, plugin_root)
            p.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", total - 1)
            p.setattr(ask_compose, "_OVERFLOW_STAGE_FLOORS", ())
            p.setattr(compose_size, "cap_refusal", lambda _t, _c, components: seen.extend(components) or "captured")
            try:
                builders[name](p, total - 1)
            except ask_compose.AskComposeRefused:
                pass
        finally:
            p.undo()
        return [{"name": n, "bytes": b} for n, b in sorted(dict.fromkeys(seen), key=lambda nb: -nb[1])]

    shapes: dict = {}
    components: dict = {}
    for name in names or ALL_SHAPE_NAMES:
        p = _Patches()
        try:
            _fixture_stack(p, plugin_root)
            shapes[name] = _size(builders[name](p, 10**9))
        finally:
            p.undo()
        components[name] = _ranking(name, shapes[name]) if ranking else []
    top = max(shapes.values())
    return {"shapes": shapes, "components": components, "max_bytes": top, "ceiling": ceiling, "margin": ceiling - top}


def compose_ready_restage(patches, hoist: bool = True, cap: int = 10**9, staged_out: Optional[dict] = None) -> str:
    """The plan-blitz ready-restage ask as `test_ask_compose_plan_blitz_ready_restage._script` composes it, runner cap `cap` (default lifted).

    `hoist` False leaves hoisting off, the shape the witness test's conftest composes. `staged_out` is the staging sink (None: no sink)."""
    from coordinator_core.ops.dispatch_emit import ask_compose, emit, prompt_fragments
    from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
    from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_plan_blitz_ready_restage import _PLAN, _SIZING, _blitz_fn

    _mask_box_terms(patches)
    if not hoist:
        patches.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
    patches.setattr(prompt_fragments, "HOIST_ENABLED", hoist)
    patches.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", cap)
    patches.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    return ask_compose.compose_ask_script(
        repo_root="REPO", prompt=None, sizing_rel=_SIZING, run_id="run-1", session_id=None,
        wrap_stage=lambda _t: (_blitz_fn({"planPath": _PLAN}), ["Size", "Plan"]), plan_blitz_text="stub",
        script_path="scratch/warp/x.mjs", in_run_commit=True, staged_out=staged_out, **REVIEW_KW,
    )


_JS_FUNC_RE = re.compile(
    r"^[ \t]*(?:(?:async[ \t]+)?function[ \t]+(\w+)[ \t]*\(|(?:const|let)[ \t]+(\w+)[ \t]*=[ \t]*(?:async[ \t]*)?\(?[\w, ]*\)?[ \t]*=>[ \t]*\{)",
    re.M,
)


def repeated_function_bodies(script: str, min_bytes: int = 512) -> list[dict]:
    """Inline JS function bodies of at least `min_bytes` that occur more than once with the same text (the declared name aside).

    A body runs from its declaration line to its matching close brace, braces inside literals, templates, comments and
    regexes skipped. Rows are `{bytes, count, names, head}`, largest total (`bytes * count`) first."""
    from coordinator_core.ops.dispatch_emit.prompt_fragments import _scan

    lits, dead = _scan(script)
    skip = sorted(lits + dead)
    starts = [s for s, _ in skip]

    def _in_dead(i: int) -> int:
        k = bisect.bisect_right(starts, i) - 1
        return skip[k][1] if k >= 0 and skip[k][0] <= i < skip[k][1] else -1

    groups: dict[str, list[str]] = {}
    for m in _JS_FUNC_RE.finditer(script):
        name = m.group(1) or m.group(2)
        brace = script.find("{", m.end() - 1 if m.group(2) else m.end())
        if brace < 0 or _in_dead(m.start() + len(m.group(0)) - len(m.group(0).lstrip())) >= 0:
            continue
        depth, i = 0, brace
        while i < len(script):
            end = _in_dead(i)
            if end >= 0:
                i = end
                continue
            c = script[i]
            if c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    break
            i += 1
        else:
            continue
        text = script[m.start() : i + 1].lstrip()
        if _size(text) >= min_bytes:
            groups.setdefault(re.sub(r"\b" + re.escape(name) + r"\b", "@", text, count=1), []).append(name)
    rows = [
        {"bytes": _size(k), "count": len(v), "names": sorted(set(v)), "head": k[:100]}
        for k, v in groups.items() if len(v) > 1
    ]
    rows.sort(key=lambda r: (-r["bytes"] * r["count"], r["head"]))
    return rows


def repeated_blocks(script: str, min_bytes: int = 512, top: int = 20) -> list[dict]:
    """Brace-balanced `{...}` blocks of at least `min_bytes` whose text occurs more than once, with the line each opens on.

    Catches repeated inline function bodies that carry no declared name (arrow callbacks, method literals). A block
    inside a larger repeated block with the same count is dropped as covered. Rows: `{bytes, count, head}`, by `bytes * count`."""

    from coordinator_core.ops.dispatch_emit.prompt_fragments import _scan

    lits, dead = _scan(script)
    skip = sorted(lits + dead)
    starts = [s for s, _ in skip]
    stack: list[int] = []
    seen: dict[str, list[int]] = {}
    i = 0
    while i < len(script):
        k = bisect.bisect_right(starts, i) - 1
        if k >= 0 and skip[k][0] <= i < skip[k][1]:
            i = skip[k][1]
            continue
        c = script[i]
        if c == "{":
            stack.append(i)
        elif c == "}" and stack:
            s = stack.pop()
            if i + 1 - s >= min_bytes // 2:
                text = script[s : i + 1]
                if _size(text) >= min_bytes:
                    seen.setdefault(text, []).append(s)
        i += 1
    rows = [(t, p) for t, p in seen.items() if len(p) > 1]
    rows.sort(key=lambda r: -len(r[0]))
    kept: list[tuple[str, list[int]]] = []
    for text, pos in rows:
        if any(text in big and len(pos) == len(bp) for big, bp in kept):
            continue
        kept.append((text, pos))
    out = [
        {"bytes": _size(t), "count": len(p), "head": script[script.rfind("\n", 0, p[0]) + 1 : p[0]].strip()[-60:] + t[:60]}
        for t, p in kept
    ]
    out.sort(key=lambda r: (-r["bytes"] * r["count"], r["head"]))
    return out[:top]


def ready_restage_table(top: int = 15, hoist: bool = True) -> dict:
    """Total of the ready-restage shape, its `_body_components` ranking (via a recompose one byte under the delivered size, which the cap is held against; refusal captured) and `repeated_function_bodies`."""
    from coordinator_core.ops.dispatch_emit import ask_compose, ask_staged_prompts, compose_size
    from coordinator_core.ops.dispatch_emit.compose_size import ASK_SCRIPT_CEILING_BYTES as ceiling

    p = _Patches()
    try:
        script = compose_ready_restage(p, hoist)
    finally:
        p.undo()
    total = _size(script)
    delivered = _size(ask_staged_prompts.deliver_script(script))
    seen: list[tuple[str, int]] = []
    p = _Patches()
    try:
        p.setattr(ask_compose, "_OVERFLOW_STAGE_FLOORS", ())
        p.setattr(compose_size, "cap_refusal", lambda _t, _c, components: seen.extend(components) or "captured")
        try:
            compose_ready_restage(p, hoist, cap=delivered - 1)
        except ask_compose.AskComposeRefused:
            pass
    finally:
        p.undo()
    return {
        "hoist": hoist, **_margin_row(total, ceiling), "runner_cap": COMPOSE_ONLY_CAP, "margin_under_cap": COMPOSE_ONLY_CAP - total,
        "components": [{"name": n, "bytes": b} for n, b in sorted(dict.fromkeys(seen), key=lambda nb: -nb[1])[:top]],
        "repeated_function_bodies": repeated_function_bodies(script),
        "repeated_blocks": repeated_blocks(script),
    }


def _flag_value(argv: list[str], flag: str, default: Optional[int] = None) -> int:
    """Integer value following `flag`; exits with a usage message when absent without a default, missing or non-numeric."""
    if flag not in argv:
        if default is None:
            raise SystemExit(f"{flag} requires an integer value")
        return default
    i = argv.index(flag) + 1
    try:
        return int(argv[i])
    except (IndexError, ValueError):
        raise SystemExit(f"{flag} requires an integer value") from None


ATTRIBUTION_PROSE_FLOOR = 150
ATTRIBUTION_CPU_SAMPLES = 5
_BLOCK_GENERATORS = ("_stage_rag_gate_js", "_review_recover_js", "_chain_emit_params_js")
_LABEL_RE = re.compile(r"label:\s*'([^']*)'")


def unstaged_prose(script: str) -> dict:
    """Runs of adjacent single-quoted literals (joined by ` + `) of at least `ATTRIBUTION_PROSE_FLOOR` bytes, grouped by agent label.

    A run takes the first `label:'X'` after it, else the last one before it, else `(none)`."""
    from coordinator_core.ops.dispatch_emit.prompt_fragments import _scan_literals

    runs: list[list[int]] = []
    for s, e in (sp for sp in _scan_literals(script) if script[sp[0]] == "'"):
        if runs and script[runs[-1][1] : s] == " + ":
            runs[-1][1] = e
        else:
            runs.append([s, e])
    labels = [(m.start(), m.group(1)) for m in _LABEL_RE.finditer(script)]
    totals: dict[str, int] = {}
    counted = 0
    for s, e in runs:
        size = _size(script[s:e])
        if size < ATTRIBUTION_PROSE_FLOOR:
            continue
        after = next((name for pos, name in labels if pos >= e), None)
        before = next((name for pos, name in reversed(labels) if pos < s), None)
        label = after or before or "(none)"
        totals[label] = totals.get(label, 0) + size
        counted += 1
    by_label = [{"label": k, "bytes": v} for k, v in sorted(totals.items(), key=lambda kv: (-kv[1], kv[0]))]
    return {"runs": counted, "bytes": sum(totals.values()), "by_label": by_label}


def _record_block_sizes(patches: "_Patches", sink: dict) -> None:
    """Wrap each block generator in `ask_compose` so every call's first argument and returned bytes land in `sink`; `patches.undo()` restores them."""
    from coordinator_core.ops.dispatch_emit import ask_compose

    def wrap(name: str, fn):
        def recorded(*args, **kwargs):
            text = fn(*args, **kwargs)
            arg = args[0] if args and isinstance(args[0], str) else None
            sink.setdefault(name, []).append({"arg": arg, "bytes": _size(text)})
            return text

        return recorded

    for name in _BLOCK_GENERATORS:
        patches.setattr(ask_compose, name, wrap(name, getattr(ask_compose, name)))


def per_stage_blocks(sink: dict) -> dict:
    """`calls`, summed `bytes` and `per_call` rows for each generator recorded in `sink`."""
    return {
        name: {"calls": len(rows), "bytes": sum(r["bytes"] for r in rows), "per_call": rows}
        for name, rows in sink.items()
    }


def bare_attribution() -> dict:
    """Bare relayed ask composed as `dispatch.emit` does (staged sink, both blitz prompts stubbed): its bytes, compose CPU, unstaged prose and block bytes."""
    import statistics
    import time

    from coordinator_core import machine_resolver
    from coordinator_core.bash_guards._heavy_admission_contract import KEY_VITEST_MAX_WORKERS
    from coordinator_core.ops.dispatch_emit import ask_compose
    from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_raw_script_under_cap import _STUB_BLITZ, _STUB_ROADMAP
    from coordinator_core.temp_layout import managed_temp_dir
    from coordinator_core.warm.caller_context import resolve_caller_context

    patches = _Patches()
    sink: dict = {}
    samples: list[float] = []
    try:
        _fixture_stack(patches, resolve_caller_context().plugin_root)
        real = machine_resolver.registry_get
        patches.setattr(
            machine_resolver, "registry_get", lambda key: 4 if key == KEY_VITEST_MAX_WORKERS else real(key)
        )
        with managed_temp_dir("ask-bytes-probe-") as tmp:
            def compose() -> str:
                return ask_compose.compose_ask_script(
                    repo_root=str(tmp), session_id=None, script_path="scratch/warp/x.mjs", prompt=_BARE_ASK,
                    sizing_rel=None, run_id="run-1", ask_source="relayed", staged_out={}, **_STUB_BLITZ, **_STUB_ROADMAP,
                )

            for _ in range(ATTRIBUTION_CPU_SAMPLES):
                start = time.process_time()
                script = compose()
                samples.append(time.process_time() - start)
            _record_block_sizes(patches, sink)
            compose()
    finally:
        patches.undo()
    return {
        "bare_relayed_base": _size(script),
        "compose_process_time_s": statistics.median(samples),
        "compose_process_time_samples_s": samples,
        "unstaged_prose_bytes": unstaged_prose(script),
        "per_stage_block_bytes": per_stage_blocks(sink),
    }


def _padded_blitz_from(plugin_root: Optional[str]) -> str:
    """The installed plan-blitz padded to the 279005 bytes the byte tests use, read from `plugin_root`."""
    from coordinator_core.ops.dispatch_emit.ask_plan_blitz import load_plan_blitz_text
    from coordinator_core.ops.dispatch_emit.tests.test_ask_script_byte_headroom import _BLITZ_BYTES

    text = load_plan_blitz_text(plugin_root)
    short = _BLITZ_BYTES - len(text.encode("utf-8"))
    return text if short < 19 else text + "\nconst __pad = '" + "x" * (short - 19) + "';\n"


PRODUCTION_HEADROOM_BYTES = 8192
PRODUCTION_CPU_SAMPLES = 5
PRODUCTION_PROFILE_TOP = 15
PRODUCTION_MEDIAN_SHAPES = ("relayed", "standalone_m_plus")
PRODUCTION_OBJECTIVE_SHAPES = tuple(f"objective_{a}_hoisted" for a in OBJECTIVE_ARMS)
PRODUCTION_SHAPES = (
    "bare", "relayed", "m_plus_parent", "m_plus_chain_child", "m_plus_em_brief", "standalone_m_plus",
    "m_plus_refire_1_notes", "m_plus_refire_24_notes",
    *(f"launcher_child_refire_{s}_{leg}" for s in TWIN_SHAPES for leg in ("base", "twin")),
    "split_production", "research_belt", "plan_blitz_ready_restage", "fresh_l_plan", *PRODUCTION_OBJECTIVE_SHAPES,
)


def _clear_compose_caches() -> None:
    """Empty every in-process memo a compose reads, so a timed compose starts cold."""
    from coordinator_core.ops.dispatch_emit import agent_body_dedupe, ask_compose, ask_staged_prompts, prompt_fragments

    ask_compose._STAGE_MEMO.clear()
    ask_compose._SCAN_SLOT[:] = [None, None]
    prompt_fragments._chunks.cache_clear()
    agent_body_dedupe._code_mask.cache_clear()
    ask_staged_prompts._decode.cache_clear()
    compact = getattr(ask_staged_prompts, "compact_delivered", None)
    if hasattr(compact, "cache_clear"):
        compact.cache_clear()


class _ComposeRecorder:
    """Records each outermost `compose_ask_script` call (script, staged sink, repo root, process time) while installed.

    Calls the composer makes into itself (the spill pass) are not recorded. Memos are cleared before each recorded
    call. With `profiler` set, the recorded call runs under it."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.profiler = None
        self._depth = 0
        self._patches = _Patches()

    def install(self) -> None:
        import time

        from coordinator_core.ops.dispatch_emit import ask_compose
        from coordinator_core.ops.dispatch_emit.tests import _reacher_leg_probe

        real = ask_compose.compose_ask_script
        rec = self

        def recorded(*args, **kwargs) -> str:
            if rec._depth:
                return real(*args, **kwargs)
            rec._depth = 1
            _clear_compose_caches()
            if rec.profiler is not None:
                rec.profiler.enable()
            start = time.process_time()
            try:
                script = real(*args, **kwargs)
            finally:
                rec._depth = 0
                if rec.profiler is not None:
                    rec.profiler.disable()
            rec.calls.append({
                "script": script, "sink": kwargs.get("staged_out"), "repo_root": kwargs.get("repo_root"),
                "cpu": time.process_time() - start,
            })
            return script

        self._patches.setattr(ask_compose, "compose_ask_script", recorded)
        if hasattr(_reacher_leg_probe, "compose_ask_script"):
            self._patches.setattr(_reacher_leg_probe, "compose_ask_script", recorded)

    def uninstall(self) -> None:
        self._patches.undo()


def _delivered_row(call: dict, ceiling: int, profiler=None) -> tuple[dict, str]:
    """The `--production` row of one recorded compose: the delivered script's bytes, margin under `ceiling` less the headroom, and compose plus deliver process time.

    `bytes` has the repo root and engine checkout counted at their reference length (as `standalone_m_plus` does) when the
    compose ran over an absolute root; `raw_bytes` is the file as written."""
    import time

    from coordinator_core.ops.dispatch_emit.ask_staged_prompts import deliver_script
    from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_script_size_budget import _measured

    if profiler is not None:
        profiler.enable()
    start = time.process_time()
    delivered = deliver_script(call["script"])
    deliver_cpu = time.process_time() - start
    if profiler is not None:
        profiler.disable()
    root = call["repo_root"]
    raw = _size(delivered)
    total = _measured(delivered, Path(root)) if root and Path(root).is_absolute() else raw
    target = ceiling - PRODUCTION_HEADROOM_BYTES
    row = {
        "bytes": total, "raw_bytes": raw, "target": target, "margin": target - total,
        "compose_process_time_s": call["cpu"] + deliver_cpu, "staged_files": len(call["sink"] or {}),
    }
    return row, delivered


def _save_shape(out: Path, name: str, delivered: str, sink: Optional[dict]) -> None:
    """Write the delivered script and each staged body of one shape under `out/<name>/`."""
    shape_dir = out / name
    (shape_dir / "staged").mkdir(parents=True, exist_ok=True)
    (shape_dir / "script.mjs").write_text(delivered, encoding="utf-8", newline="\n")
    for key, text in (sink or {}).items():
        (shape_dir / "staged" / key.replace("/", "__").replace("\\", "__")).write_text(str(text), encoding="utf-8", newline="\n")


def _profile_top(profiler, top: int) -> list[dict]:
    """The `top` functions of `profiler` by own time: {function, own_time_s, calls}."""
    import pstats

    stats = pstats.Stats(profiler).stats
    ranked = sorted(stats.items(), key=lambda kv: -kv[1][2])[:top]
    return [
        {"function": f"{Path(f).name}:{line}({fn})", "own_time_s": round(tt, 6), "calls": nc}
        for (f, line, fn), (_cc, nc, tt, _ct, _callers) in ranked
    ]


def production_table(plugin_root: Optional[str] = None, out: Optional[Path] = None) -> dict:
    """Every script production emits: delivered bytes, margin under `ceiling - 8192` and compose process time, per shape.

    Shapes are `PRODUCTION_SHAPES`, each composed as `dispatch.emit` does (hoisted, with a staged sink) and counted after
    `deliver_script`. A shape that fails to compose is `{error}` instead of a row. CPU is the median of
    `PRODUCTION_CPU_SAMPLES` cold compose-plus-deliver samples for `PRODUCTION_MEDIAN_SHAPES`, one sample elsewhere.
    `profile_standalone_m_plus` is the cProfile top by own time of one further standalone_m_plus compose. With `out`, each
    shape's script and staged bodies are saved under `out/<shape>/`. Every patch is undone on return."""
    import cProfile
    import statistics

    from coordinator_core.ops.dispatch_emit.compose_size import ASK_SCRIPT_CEILING_BYTES as ceiling

    if plugin_root is None:
        from coordinator_core.warm.caller_context import resolve_caller_context

        plugin_root = resolve_caller_context().plugin_root
    padded = _padded_blitz_from(plugin_root)
    rec = _ComposeRecorder()
    shapes: dict = {}
    profile: list = []

    def relayed() -> None:
        from coordinator_core.ops.dispatch_emit import ask_compose

        p = _Patches()
        try:
            _fixture_stack(p, plugin_root)
            ask_compose.compose_ask_script(
                repo_root=str(_REPO_ROOT), prompt=_BARE_ASK, sizing_rel=None, run_id="ask-probe-000000", session_id=None,
                ask_source="relayed", staged_out={},
            )
        finally:
            p.undo()

    def fixtured(fn) -> object:
        def run() -> None:
            p = _Patches()
            try:
                _fixture_stack(p, plugin_root)
                fn()
            finally:
                p.undo()

        return run

    def record(names: tuple[str, ...], fn, repeats: int = 1, extra=None) -> None:
        """Run `fn` `repeats` times; its recorded compose calls (in order) are `names`' rows, CPU the median over the repeats."""
        samples: list[list[float]] = [[] for _ in names]
        last: list = []
        try:
            for _ in range(repeats):
                rec.calls.clear()
                result = fn()
                if len(rec.calls) < len(names):
                    raise RuntimeError(f"{len(rec.calls)} compose calls recorded, {len(names)} expected for {names}")
                last = rec.calls[-len(names):]
                for i, call in enumerate(last):
                    samples[i].append(_delivered_row(call, ceiling)[0]["compose_process_time_s"])
            for i, (name, call) in enumerate(zip(names, last)):
                row, delivered = _delivered_row(call, ceiling)
                row["compose_process_time_s"] = statistics.median(samples[i])
                if repeats > 1:
                    row["compose_process_time_samples_s"] = samples[i]
                if extra is not None:
                    row.update(extra(name, result) or {})
                shapes[name] = row
                if out is not None:
                    _save_shape(Path(out), name, delivered, call["sink"])
        except Exception as exc:
            for name in names:
                shapes[name] = {"error": f"{type(exc).__name__}: {exc}"}

    rec.install()
    try:
        record(("bare", "relayed_ceiling_arm", "m_plus_parent", "m_plus_chain_child", "m_plus_em_brief"),
               fixtured(lambda: ceiling_table(padded)))
        shapes.pop("relayed_ceiling_arm", None)
        record(("relayed",), relayed, PRODUCTION_CPU_SAMPLES)
        record(("standalone_m_plus",), lambda: standalone_m_plus(plugin_root), PRODUCTION_CPU_SAMPLES)
        for n in (1, 24):
            record((f"m_plus_refire_{n}_notes",), fixtured(lambda n=n: refire_table(padded, (n,))))
        for shape in TWIN_SHAPES:
            twins: dict = {}

            def staged(shape: str = shape, twins: dict = twins) -> dict:
                twins.update(staged_twin(shape, plugin_root))
                return twins

            record((f"launcher_child_refire_{shape}_base",), staged,
                   extra=lambda _n, result: {"manifest_bytes": result["manifest_bytes"]})
            if "error" in shapes[f"launcher_child_refire_{shape}_base"]:
                shapes[f"launcher_child_refire_{shape}_twin"] = dict(shapes[f"launcher_child_refire_{shape}_base"])
            else:
                shapes[f"launcher_child_refire_{shape}_twin"] = {
                    "bytes": twins["total"], "target": ceiling - PRODUCTION_HEADROOM_BYTES,
                    "margin": ceiling - PRODUCTION_HEADROOM_BYTES - twins["total"],
                    "compose_process_time_s": None, "refused": twins["refused"],
                }
        for name in ("split_production", "research_belt", "plan_blitz_ready_restage", *PRODUCTION_OBJECTIVE_SHAPES):
            record((name,), lambda name=name: all_shape_bytes(plugin_root, names=(name,), ranking=False))
        record(("fresh_l_plan",), lambda: fresh_l_plan(plugin_root=plugin_root))
        rec.profiler = cProfile.Profile()
        rec.calls.clear()
        try:
            standalone_m_plus(plugin_root)
            _delivered_row(rec.calls[-1], ceiling, profiler=rec.profiler)
            profile = _profile_top(rec.profiler, PRODUCTION_PROFILE_TOP)
        except Exception as exc:
            profile = [{"error": f"{type(exc).__name__}: {exc}"}]
    finally:
        rec.profiler = None
        rec.uninstall()
    return {
        "ceiling": ceiling, "target": ceiling - PRODUCTION_HEADROOM_BYTES, "shapes": shapes,
        "profile_standalone_m_plus": profile,
    }


COMPOSE_ONLY_CAP = 524288


def _flag_text(argv: list[str], flag: str) -> str:
    """The value following `flag`; exits with a usage message naming `flag` when it is absent or has no value."""
    i = argv.index(flag) + 1 if flag in argv else len(argv)
    if i >= len(argv) or argv[i].startswith("--"):
        raise SystemExit(f"{flag} requires a value (compose-only writes only under --out, never into state/warp)")
    return argv[i]


def _scope_selection(scope) -> dict:
    """`{"rows": sorted, "agents": sorted}` of a worker scope or recorded selection; absent keys read as empty."""
    scope = scope if isinstance(scope, dict) else {}
    return {key: sorted(str(v) for v in (scope.get(key) or ())) for key in ("rows", "agents")}


def recorded_selection(run_dir: Path) -> Optional[dict]:
    """The rows/agents selection recorded in `run_dir/run-stage.json`, read-only; None when the file records none."""
    try:
        stage = json.loads((run_dir / "run-stage.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(stage, dict):
        return None
    holder = stage.get("selection") if isinstance(stage.get("selection"), dict) else stage
    if not any(key in holder for key in ("rows", "agents")):
        return None
    return _scope_selection(holder)


def compose_only_arm(run_id: str, out: Path, repo_root: Path = _REPO_ROOT) -> dict:
    """Compose the halted run's resume script under `out` only, verify its staged bodies, and report the byte count.

    `repo_root` is the checkout holding the halted run's record dir. A compose refusal (`_OverCap` included) is
    reported as `{run_id, over_cap_refusal, under_cap: false, cap}` instead of raising.

    `worker_scope_unchanged` compares the composed worker scope's rows/agents with the selection recorded in the
    run's own `run-stage.json`; it is None, with `worker_scope_basis` naming why, when the record holds no selection.
    """
    from coordinator_core.ops.dispatch_emit import ask_staged_prompts, halt_resume_build
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    from coordinator_core.ops.dispatch_emit.ask_compose import AskComposeRefused

    out = Path(out)
    repo_root = Path(repo_root)
    try:
        result = halt_resume_build.compose_only(repo_root, run_id, out)
    except AskComposeRefused as exc:
        return {"run_id": run_id, "over_cap_refusal": str(exc), "under_cap": False, "cap": COMPOSE_ONLY_CAP}
    try:
        ask_staged_prompts.verify(out)
        verified = "ok"
    except ask_staged_prompts.StagedBodyRefused as exc:
        verified = f"refused: {exc}"
    recorded = recorded_selection(record_dir(repo_root, run_id))
    composed = _scope_selection(result.get("worker_scope"))
    size = int(result["bytes"])
    return {
        "run_id": run_id,
        "bytes": size,
        "cap": COMPOSE_ONLY_CAP,
        "under_cap": size < COMPOSE_ONLY_CAP and all(c["under_cap"] for c in result.get("children", [])),
        "children": result.get("children", []),
        "verify": verified,
        "worker_scope_unchanged": None if recorded is None else recorded == composed,
        "worker_scope_basis": "run-stage.json" if recorded is not None else "run-stage.json records no rows/agents selection",
        "worker_scope": composed,
    }


def overcap_fixtures_arm(plugin_root: Optional[str] = None) -> list[dict]:
    """One row per over-cap fixture (865282, 612e96) composed at the runner cap: `{fixture, bytes, under_cap, parts, dropped, over_cap_refusal?}`.

    A refusal is reported in `over_cap_refusal` with its byte count in `bytes`, never raised; `dropped` names every
    fixture input (staged prompt, reviewer, note) absent from the parent, the children and the sink."""
    from coordinator_core.ops.dispatch_emit.tests import _overcap_5d1c33_fixtures as fx
    from coordinator_core.warm.caller_context import resolve_caller_context

    plugin_root = plugin_root or resolve_caller_context().plugin_root
    return [fx.result_row(fx.compose_fixture(f, plugin_root)) for f in fx.FIXTURES]


def main(argv: list[str]) -> int:
    if "--overcap-fixtures" in argv:
        for row in overcap_fixtures_arm():
            print(json.dumps(row))
        return 0
    if "--resume-run" in argv or "--compose-only" in argv:
        if "--compose-only" not in argv:
            raise SystemExit("--resume-run requires --compose-only")
        if "--resume-run" not in argv:
            raise SystemExit("--compose-only requires --resume-run <run-id>")
        run_id = _flag_text(argv, "--resume-run")
        repo_root = Path(_flag_text(argv, "--repo-root")) if "--repo-root" in argv else _REPO_ROOT
        print(json.dumps(compose_only_arm(run_id, Path(_flag_text(argv, "--out")), repo_root)))
        return 0
    if "--literal-split" in argv:
        print(json.dumps(literal_split()))
        return 0
    if "--ready-restage" in argv:
        print(json.dumps(ready_restage_table(hoist="--no-hoist" not in argv), indent=2))
        return 0
    if "--bare-attribution" in argv:
        print(json.dumps(bare_attribution()))
        return 0
    if "--plan-bytes" in argv:
        rows = _flag_value(argv, "--rows", 14)
        print(json.dumps(plan_size_arm(_flag_value(argv, "--plan-bytes"), rows)))
        return 0
    if "--fresh-l" in argv:
        print(json.dumps(fresh_l_plan(notes=_flag_value(argv, "--notes", 0))))
        return 0
    if "--manifest" in argv:
        default = _REPO_ROOT / _DIR / "tests" / "fixtures" / "manifest_e9481e_0725e6.json.gz"
        from coordinator_core.ops.dispatch_emit.compose_size_probe import flag_text

        given = flag_text(argv, "--manifest")
        print(json.dumps(manifest_arm(Path(given) if given else default)))
        return 0
    if "--production" in argv:
        out = Path(_flag_text(argv, "--out")) if "--out" in argv else None
        print(json.dumps(production_table(out=out)))
        return 0
    if "--all-shapes" in argv:
        print(json.dumps(all_shape_bytes()))
        return 0
    if "--at-sha" in argv:
        _install_sha_modules(argv[argv.index("--at-sha") + 1])
    if "--attribute" in argv:
        print(json.dumps(attribute()))
        return 0
    if "--literal-delta" in argv:
        print(json.dumps(literal_delta()))
        return 0
    if "--pad-notes" in argv:
        from coordinator_core.ops.dispatch_emit.tests.test_ask_script_byte_headroom import _padded_plan_blitz_text

        p = _Patches()
        try:
            from coordinator_core.warm.caller_context import resolve_caller_context

            _fixture_stack(p, resolve_caller_context().plugin_root)
            n = _flag_value(argv, "--pad-notes")
            print(json.dumps(refire_table(_padded_plan_blitz_text(), (1, n))))
        finally:
            p.undo()
        return 0
    pad = _flag_value(argv, "--pad-blitz", 0)
    print(json.dumps(measure(literals="--no-literals" not in argv, pad_blitz=pad)))
    return 0


if __name__ == "__main__":
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))
    from coordinator_core.benchmarks import declare_benchmark_origin

    declare_benchmark_origin()
    sys.exit(main(sys.argv[1:]))
