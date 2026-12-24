"""The halt commit's gates share one parse per text, answer the same scoped or not, and are charged by name."""

from __future__ import annotations

import ast
import json
import sys
import time
from collections import Counter
from contextlib import ExitStack
from pathlib import Path

import pytest

from coordinator_core.authoring_leaks import HeadView, import_closure
from coordinator_core.authoring_leaks.tests._git_fixture import git, write
from coordinator_core.benchmarks import fixture_settings_home
from coordinator_core.benchmarks import land_run_leg_budget_profile as prof
from coordinator_core.git import call_io_scope
from coordinator_core.git.run import run_git
from coordinator_core.ops.ceremony import commit_gates, commit_v2, landed_names
from coordinator_core.ops.dispatch_emit import land_deadline, land_run

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _fresh_caches() -> None:
    import_closure._parse_recent.cache_clear()
    import_closure._target_bound_names.cache_clear()
    landed_names._PARSE_CACHE.clear()


@pytest.fixture
def halt_source(tmp_path: Path, monkeypatch) -> Path:
    """An empty peer-record source, with the fixture session's environment."""
    source = tmp_path / "source"
    source.mkdir()
    monkeypatch.setenv("COORDINATOR_SESSION_ID", prof.HALT_SESSION)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setattr(land_run, "_launch_close_job", lambda *a, **k: True)
    return source


def test_a_halt_commit_computes_each_files_import_state_and_name_check_once(
    tmp_path: Path, halt_source: Path, monkeypatch
) -> None:
    _fresh_caches()
    prefilters: Counter = Counter()
    parses: Counter = Counter()
    scoped_gates: list = []
    real_hits, real_parse, real_gate = import_closure._alias_hits, ast.parse, commit_v2.attribution_gate

    def hits(wt_text, rel, added):
        prefilters[(rel, wt_text)] += 1
        return real_hits(wt_text, rel, added)

    def parse(src, *a, **k):
        # commit_gates keeps its own parse cache, outside this pin.
        if Path(sys._getframe(1).f_code.co_filename).name in ("import_closure.py", "landed_names.py"):
            parses[src.decode() if isinstance(src, bytes) else src] += 1
        return real_parse(src, *a, **k)

    def watching_gate(*a, **k):
        scoped_gates.append(call_io_scope.scope_open())
        return real_gate(*a, **k)

    monkeypatch.setattr(import_closure, "_alias_hits", hits)
    monkeypatch.setattr(ast, "parse", parse)
    monkeypatch.setattr(commit_v2, "attribution_gate", watching_gate)

    with fixture_settings_home(tmp_path), ExitStack() as stack:
        root, _run_id, params = prof.build_halt_landing_fixture(halt_source, 20, "review_blocked", stack)
        reply = land_run._handler(dict(params), repo_root=root / ".git")
        landed = run_git(["show", "--name-only", "--format=", "HEAD"], cwd=str(root)).stdout

    changed = {rel for group in prof.halt_landing_paths(20) for rel in group}
    assert changed <= set(landed.split()), reply
    assert scoped_gates == [True], "a nested or closed scope would lose the shared parses"
    assert {rel for rel, _ in prefilters} >= changed
    assert set(prefilters.values()) == {1}
    assert parses and set(parses.values()) == {1}


def test_time_burned_in_a_gate_is_charged_to_that_gate_in_land_legs(
    tmp_path: Path, halt_source: Path, monkeypatch
) -> None:
    real_gate = commit_v2.leak_gate

    def burning_gate(*a, **k):
        stop = time.thread_time() + 3.0
        while time.thread_time() < stop:
            pass
        return real_gate(*a, **k)

    monkeypatch.setattr(commit_v2, "leak_gate", burning_gate)
    monkeypatch.setattr(land_deadline, "LAND_BUDGET_SECS", 2.5)
    monkeypatch.setattr(land_deadline, "RESERVE_SECS", 0.0)

    with fixture_settings_home(tmp_path), ExitStack() as stack:
        root, run_id, params = prof.build_halt_landing_fixture(halt_source, 4, "review_blocked", stack)
        reply = land_run._handler(dict(params), repo_root=root / ".git")
        receipt = json.loads((root / "state" / "warp" / run_id / "land-legs.json").read_text(encoding="utf-8"))

    charged: Counter = Counter()
    for leg in receipt["legs"]:
        charged[leg["leg"]] += leg.get("process_time_ms") or 0.0
    assert charged.most_common(1)[0][0] == "commit_gates.leak_gate", (reply, charged)
    assert charged["commit_gates.leak_gate"] >= 2900


HEAD_FILES = {"pkg/__init__.py": "", "pkg/lib.py": "def old():\n    return 1\n"}
LANDING = ["pkg/user.py"]
CASES = {
    "clean": "from pkg import lib\n\n\ndef go():\n    return lib.old() + getattr(lib, 'old')()\n",
    "finding": "from pkg import lib\nfrom pkg.lib import fresh\n\n\ndef go():\n    return lib.fresh() + getattr(lib, 'fresh')()\n",
    "unparseable": "from pkg import lib\nfrom pkg.lib import fresh\n\ndef (:\n    lib.fresh\n",
}


@pytest.fixture
def root(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q")
    for rel, text in HEAD_FILES.items():
        write(tmp_path, rel, text)
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "head")
    write(tmp_path, "pkg/lib.py", "def old():\n    return 1\n\n\ndef fresh():\n    return 2\n")
    return tmp_path


def _reader(root: Path):
    """Landed bytes: the landing paths' worktree bytes, HEAD's for everything else."""
    def read(rel: str):
        if rel in LANDING:
            return (root / rel).read_bytes()
        return HEAD_FILES[rel].encode() if rel in HEAD_FILES else None

    return read


def _gates(root: Path) -> list:
    read = _reader(root)
    closure = commit_gates.import_closure_gate(root, LANDING, read_source=read)
    names = landed_names.uncommitted_name_refusals(root, LANDING, read)
    findings = import_closure.detect(root, LANDING, HeadView(root, LANDING))
    return [(closure.passed, closure.diagnostics), names, findings]


@pytest.mark.parametrize("case", sorted(CASES))
def test_each_gate_answers_the_same_scoped_as_unscoped(root: Path, case: str) -> None:
    write(root, LANDING[0], CASES[case])
    _fresh_caches()
    plain = _gates(root)
    _fresh_caches()
    with call_io_scope.call_io_scope():
        first = _gates(root)
        again = _gates(root)
    assert first == plain
    assert again == plain
    if case == "finding":
        assert plain[1] and plain[2]
    else:
        assert plain[1] == [] and plain[2] == []


@pytest.mark.parametrize("changed", ["landed_text", "import_target"])
def test_a_second_detect_in_one_scope_sees_a_changed_text_or_target(root: Path, changed: str) -> None:
    write(root, LANDING[0], CASES["finding"])
    with call_io_scope.call_io_scope():
        head = HeadView(root, LANDING)
        assert import_closure.detect(root, LANDING, head)
        kwargs: dict = {}
        if changed == "landed_text":
            kwargs["landed_text"] = lambda rel: CASES["clean"]
        else:
            write(root, "pkg/lib.py", "def old():\n    return 1\n")
        scoped = import_closure.detect(root, LANDING, head, **kwargs)
    _fresh_caches()
    assert scoped == import_closure.detect(root, LANDING, HeadView(root, LANDING), **kwargs)
