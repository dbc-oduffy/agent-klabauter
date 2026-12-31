"""Per-phase profile of one non-dry 3-path `ceremony.commit_v2` landing on a example-game-repo-shaped dirty tree.

Builds a synthetic repo under `paths.scratch_root` (unset is a refusal naming the key) holding
tracked files, `--modified` unstaged edits, `--untracked` untracked files, a few unstaged deletions
and two staged deletions owned by a peer, then lands three scoped paths through
`commit_v2._handler` with git hooks installed. A 1k-path control tree is measured the same way, so
the output shows whether cost follows the pathspec or the dirty tree.

    python -m coordinator_core.benchmarks.commit_v2_dirty_tree_scaling --json

Per phase (the `PhaseLedger` names, exclusive of nested phases): wall ms, process ms (this process
plus the charged-child bucket), spawn count (the `subprocess.Popen` audit event). The dominant phase
carries its most-sampled stacks. `foreign_index` hashes every index entry outside the pathspec and
lists the staged deletions before and after: both must be unchanged. A synthetic repo only: nothing
here commits to a production repo. A throwaway warmup landing runs first so import cost is never
charged to the control tree. The dominant phase is selected by process time, with wall time breaking
ties between phases whose process times fall in the same Windows accounting tick.

Hooks are installed but `commit_v2` writes objects in-process and fires none, so `hooks.fired` is empty
and the excluded hook-chain cost reads 0 ms / 0 spawns. `foreign_index.raw_index_unchanged` is False by
design (the owned entries change); `entries_unchanged` is the peer-preservation check.

`--packed-py N` packs N tracked .py blobs into HEAD and `--v7-shape` makes the landing remove a test
def and an imported name, which engages the import-closure gate's removed-name importer search.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import hashlib
import json
import os
import struct
import sys
import threading
import time
import traceback
import types
import uuid
from collections import Counter
from pathlib import Path
from typing import Callable, Generator, Optional
from unittest.mock import patch

from coordinator_core.benchmarks import declare_benchmark_origin, fixture_settings_home
from coordinator_core.git.run import run_git

SCRATCH_KEY = "paths.scratch_root"
SELF = "dts-self"
BAR_MS = 500.0
EXAMPLE_GAME_REPO_UNTRACKED = 12000
EXAMPLE_GAME_REPO_MODIFIED = 1800
CONTROL_UNTRACKED = 1000
CONTROL_MODIFIED = 150
DELETED_UNSTAGED = 5
FOREIGN_STAGED_DELETIONS = 2
SAMPLE_INTERVAL_SECS = 0.005
_TOP_STACKS = 3
_STACK_DEPTH = 8
_OUTSIDE = "(outside any phase)"


def resolve_scratch_root() -> Path:
    """`paths.scratch_root`; unset raises a RuntimeError naming the key."""
    from coordinator_core import run_scratch

    value = run_scratch.configured(SCRATCH_KEY)
    if not value:
        raise RuntimeError(f"{SCRATCH_KEY} is unset; set it in the settings home before running this benchmark")
    return Path(value)


def _git(repo: Path, *args: str) -> str:
    result = run_git(list(args), cwd=str(repo), bulk=True)
    if result.returncode != 0:
        reason = "timed out" if result.timed_out else f"rc={result.returncode}"
        raise RuntimeError(f"fixture git {' '.join(args)} failed ({reason}): {result.stderr.strip()}")
    return result.stdout


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


_HOOK = "#!/bin/sh\necho ran >> \"$(git rev-parse --git-dir)/hook-ran-$(basename \"$0\")\"\nexit 0\n"


def _install_hooks(repo: Path) -> list[str]:
    hooks = repo / ".git" / "hooks"
    names = ["pre-commit", "commit-msg", "post-commit"]
    for name in names:
        path = hooks / name
        path.write_text(_HOOK, encoding="utf-8", newline="\n")
        path.chmod(0o755)
    return names


def _hooks_fired(repo: Path) -> list[str]:
    return sorted(p.name.removeprefix("hook-ran-") for p in (repo / ".git").glob("hook-ran-*"))


def build_fixture(
    parent: Path, untracked: int, modified: int, packed_py: int = 0, v7_shape: bool = False,
    *, staged_peer: bool = True, path_count: int = 3, tracked: int = EXAMPLE_GAME_REPO_MODIFIED,
) -> tuple[Path, dict]:
    """A repo under `parent` with `modified` unstaged edits, `untracked` new files, unstaged deletions
    and two staged deletions; returns `(repo, commit_v2 params)` for a 3-path landing."""
    from coordinator_core.session import core as session_core

    repo = parent / ("dts-" + uuid.uuid4().hex[:10])
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "config", "index.version", "2")
    _write(repo, "README.md", "seed\n")
    for i in range(tracked):
        _write(repo, f"pkg/m{i // 100:03d}/mod{i}.txt", f"seed {i}\n")
    for i in range(DELETED_UNSTAGED):
        _write(repo, f"gone/g{i}.txt", f"gone {i}\n")
    foreign = [
        "state/sizings/2026-12/2026-12-13-register-ue56-thin-source-2cc04c.yaml",
        "state/warp/ask-20261213T145517-2cc04c/halted.json",
    ]
    for rel in foreign:
        _write(repo, rel, "peer: 1\n")
    targets = "from helpers import table_file_name, other\n\n\ndef run():\n    return other()\n"
    tests = "def test_a():\n    assert 1\n\n\ndef test_fifa_v5_writer_preserves_vertex_columns():\n    assert 1\n"
    test_path = "test_likeness_target_delivery.py"
    _write(repo, "targets.py", targets)
    _write(repo, "helpers.py", "def table_file_name():\n    return 'a'\n\n\ndef other():\n    return 1\n")
    _write(repo, test_path, tests)
    for i in range(packed_py):
        _write(repo, f"lib/p{i // 200:03d}/m{i}.py", f"import helpers\n\n\ndef f{i}():\n    return helpers.other() + {i}\n" + "# pad\n" * 40)
    _git(repo, "add", "-A")
    _git(repo, "-c", "core.hooksPath=.git/no-hooks", "commit", "-q", "--date=2000-01-01T00:00:00Z", "-m", "seed")
    delta_blobs = 0
    if packed_py:
        _git(repo, "repack", "-adf", "--depth=50", "--window=50")
        for index in (repo / ".git" / "objects" / "pack").glob("*.idx"):
            delta_blobs += sum(
                len(fields) == 7 and fields[1] == "blob"
                for fields in (line.split() for line in _git(repo, "verify-pack", "-v", str(index)).splitlines())
            )
        if packed_py >= 5000 and not delta_blobs:
            raise RuntimeError("synthetic pack has no delta-compressed blobs")
    hooks = _install_hooks(repo)
    os.environ["COORDINATOR_SESSION_ID"] = SELF
    os.environ.pop("CLAUDE_SESSION_ID", None)
    os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
    session_core.init(SELF, cwd=str(repo))
    if staged_peer:
        _git(repo, "rm", "-q", "--", *foreign)
    for i in range(DELETED_UNSTAGED):
        (repo / f"gone/g{i}.txt").unlink()
    for i in range(modified):
        _write(repo, f"pkg/m{i // 100:03d}/mod{i}.txt", f"edited {i}\n")
    for i in range(untracked):
        _write(repo, f"state/warp/ask-x{i // 50:04d}/f{i}.md", f"u {i}\n")
    if v7_shape:
        _write(repo, "targets.py", "from helpers import other\n\n\ndef run():\n    return other()\n")
        _write(repo, test_path, "def test_a():\n    assert 1\n")
    else:
        _write(repo, "targets.py", targets.replace("return other()", "return other() + 1"))
        _write(repo, test_path, tests.replace("assert 1", "assert 2", 1))
    _write(repo, "new_module.py", "def fresh():\n    return 1\n")
    params = {
        "paths": ["targets.py", test_path, "new_module.py"][:path_count],
        "message": "dirty tree scaling profile\n\nSession-Id: " + SELF + "\n",
    }
    return repo, {"params": params, "foreign": foreign, "hooks": hooks, "delta_blobs": delta_blobs}


def foreign_index(repo: Path, pathspec: list[str]) -> dict:
    """Hash the binary entries outside `pathspec`, the staged deletions, and the complete index."""
    from coordinator_core.git.index_write import _entry_name, _walk_entries

    raw = (repo / ".git" / "index").read_bytes()
    header, version, count = struct.unpack_from(">4sII", raw)
    if header != b"DIRC" or version != 2:
        raise RuntimeError(f"fixture index is not v2 (version={version})")
    starts, end = _walk_entries(raw, count)
    scope = {p.encode("utf-8") for p in pathspec}
    outside = [
        raw[start:stop]
        for start, stop in zip(starts, [*starts[1:], end])
        if _entry_name(raw, start) not in scope
    ]
    deleted = sorted(_git(repo, "diff", "--cached", "--name-only", "--diff-filter=D").split())
    return {
        "entries": len(outside),
        "entries_sha256": hashlib.sha256(b"".join(outside)).hexdigest(),
        "staged_deletions": deleted,
        "index_file_sha256": hashlib.sha256(raw).hexdigest(),
    }


def _short(frame_summary: traceback.FrameSummary) -> str:
    name = Path(frame_summary.filename).as_posix()
    marker = name.rfind("coordinator_core/")
    rel = name[marker:] if marker >= 0 else Path(name).name
    return f"{rel}:{frame_summary.lineno}:{frame_summary.name}"


class Profiler:
    """Exclusive per-phase wall, process time and spawns, plus per-phase sampled stacks.

    Installed as `commit_v2.PhaseLedger`. Time and spawns are charged to the innermost open phase;
    process time is this process's CPU plus the engine's charged-child bucket."""

    def __init__(self) -> None:
        self.stack: list[str] = []
        self.wall: dict[str, float] = {}
        self.cpu: dict[str, float] = {}
        self.spawns: dict[str, int] = {}
        self.calls: dict[str, int] = {}
        self.samples: dict[str, Counter] = {}
        self.sample_counts: Counter = Counter()
        self._spawn_count = 0
        self._mark = (0.0, 0.0, 0)
        self._main = threading.get_ident()
        self._stop = threading.Event()
        self._sampler: Optional[threading.Thread] = None
        self.total_wall = 0.0
        self.total_cpu = 0.0
        self.total_spawns = 0
        self.sampling = False

    def _on_audit(self, event: str, args: tuple) -> None:
        if event in ("subprocess.Popen", "os.system"):
            self._spawn_count += 1

    @staticmethod
    def _child_secs() -> float:
        if os.name != "nt":
            import resource

            usage = resource.getrusage(resource.RUSAGE_CHILDREN)
            return usage.ru_utime + usage.ru_stime
        ipc = sys.modules.get("coordinator_core.ipc")
        bucket = getattr(getattr(ipc, "_op_cpu_secs_var", None), "get", lambda: None)()
        return float(sum(bucket)) if bucket else 0.0

    def _now(self) -> tuple[float, float, int]:
        return time.monotonic() * 1000.0, (time.process_time() + self._child_secs()) * 1000.0, self._spawn_count

    def _charge(self) -> tuple[float, float, int]:
        now = self._now()
        name = self.stack[-1] if self.stack else _OUTSIDE
        self.wall[name] = self.wall.get(name, 0.0) + (now[0] - self._mark[0])
        self.cpu[name] = self.cpu.get(name, 0.0) + (now[1] - self._mark[1])
        self.spawns[name] = self.spawns.get(name, 0) + (now[2] - self._mark[2])
        self._mark = now
        return now

    def _sample_loop(self) -> None:
        while not self._stop.wait(SAMPLE_INTERVAL_SECS):
            frame = sys._current_frames().get(self._main)
            if frame is None:
                continue
            phase = self.stack[-1] if self.stack else _OUTSIDE
            summary = traceback.extract_stack(frame)
            inner = [_short(f) for f in summary if "benchmarks/commit_v2_dirty_tree_scaling" not in Path(f.filename).as_posix()]
            key = " <- ".join(reversed(inner[-_STACK_DEPTH:]))
            self.samples.setdefault(phase, Counter())[key] += 1
            self.sample_counts[phase] += 1

    def start(self, sample: bool) -> None:
        sys.addaudithook(self._on_audit)
        self._spawn_count = 0
        self._mark = self._now()
        self._start = self._mark
        self.sampling = sample
        if sample:
            self._sampler = threading.Thread(target=self._sample_loop, daemon=True, name="dts-sampler")
            self._sampler.start()

    def finish(self) -> None:
        end = self._charge()
        self._stop.set()
        if self._sampler is not None:
            self._sampler.join(2.0)
        self.total_wall = end[0] - self._start[0]
        self.total_cpu = end[1] - self._start[1]
        self.total_spawns = end[2] - self._start[2]
        self._spawn_count = -(1 << 60)  # the audit hook cannot be removed; park it

    def ledger_class(self) -> type:
        """A `PhaseLedger` subclass that also charges this profiler's exclusive per-phase rows."""
        import contextlib
        from typing import ContextManager, Generator

        from coordinator_core.ops.ceremony.commit_v2_phases import PhaseLedger

        profiler = self

        class _Ledger(PhaseLedger):
            def phase(self, name: str) -> ContextManager[None]:
                @contextlib.contextmanager
                def bracket() -> Generator[None]:
                    profiler._charge()
                    profiler.stack.append(name)
                    profiler.calls[name] = profiler.calls.get(name, 0) + 1
                    try:
                        with PhaseLedger.phase(self, name):
                            yield
                    finally:
                        profiler._charge()
                        profiler.stack.pop()

                return bracket()

            def emit(self, *args, **kwargs) -> None:  # the sink row is not a measured cost
                return None

        return _Ledger

    def rows(self) -> list[dict]:
        names = sorted(self.cpu, key=lambda n: -self.cpu[n])
        return [
            {
                "phase": n,
                "wall_ms": round(self.wall.get(n, 0.0), 2),
                "process_ms": round(self.cpu.get(n, 0.0), 2),
                "spawns": self.spawns.get(n, 0),
                "calls": self.calls.get(n, 0),
            }
            for n in names
        ]

    def dominant(self) -> Optional[dict]:
        if not self.cpu:
            return None
        name = max((n for n in self.cpu if n != _OUTSIDE), key=lambda n: (self.cpu[n], self.wall[n]), default=_OUTSIDE)
        top = [
            {"samples": count, "stack": stack}
            for stack, count in self.samples.get(name, Counter()).most_common(_TOP_STACKS)
        ]
        return {
            "phase": name,
            "process_ms": round(self.cpu[name], 2),
            "wall_ms": round(self.wall.get(name, 0.0), 2),
            "spawns": self.spawns.get(name, 0),
            "samples": self.sample_counts.get(name, 0),
            "top_stacks": top,
        }


def parsed_path(frame: types.FrameType) -> str:
    """The repo path the gate is parsing at `frame`: its `importer` local (HEAD importer scan), else `rel`."""
    for name in ("importer", "rel"):
        value = frame.f_locals.get(name)
        if isinstance(value, str):
            return value
    return "<unknown>"


class GateProbe:
    """Process ms, spawns and the parsed path set of `import_closure_gate`, measured inside the gate call only."""

    def __init__(self) -> None:
        self.active = False
        self.calls = 0
        self.process_ms = 0.0
        self.spawns = 0
        self.parsed: list[str] = []

    def wrap(self, gate: Callable[..., object], profiler: "Profiler") -> Callable[..., object]:
        def probed(*args, **kwargs) -> object:
            before = profiler._now()
            self.active = True
            try:
                return gate(*args, **kwargs)
            finally:
                self.active = False
                after = profiler._now()
                self.calls += 1
                self.process_ms += after[1] - before[1]
                self.spawns += after[2] - before[2]

        return probed

    def report(self) -> dict:
        return {
            "calls": self.calls,
            "process_ms": round(self.process_ms, 2),
            "spawns": self.spawns,
            "parsed_paths": sorted(set(self.parsed)),
            "parse_calls": len(self.parsed),
        }


def measure(
    parent: Path, label: str, untracked: int, modified: int, packed_py: int, v7_shape: bool,
    sample: bool, **fixture_options,
) -> dict:
    """Build one tree and land its 3 paths through `commit_v2._handler`; returns the profile."""
    from coordinator_core import ipc
    from coordinator_core.ops.ceremony import commit_v2

    session_env_keys = ("COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID")
    saved_env = {k: os.environ.get(k) for k in session_env_keys}

    def _restore_env() -> None:
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    t_build = time.monotonic()
    try:
        repo, fx = build_fixture(parent, untracked, modified, packed_py, v7_shape, **fixture_options)
    except BaseException:
        _restore_env()
        raise
    build_secs = round(time.monotonic() - t_build, 1)
    params = fx["params"]
    dirty = len(_git(repo, "status", "--porcelain=v1", "-uall").splitlines())
    before = foreign_index(repo, params["paths"])
    head_before = _git(repo, "rev-parse", "HEAD").strip()
    profiler = Profiler()
    original = commit_v2.PhaseLedger
    from coordinator_core.ops.ceremony import commit_gates

    candidates = []
    parser_calls = 0
    parse = commit_gates.ast.parse
    removed_name_scan = commit_gates._removed_names_dangling.__code__
    parse_cached = commit_gates._parse_cached.__code__

    gate_probe = GateProbe()

    def count_parse(*args, **kwargs) -> ast.AST:
        nonlocal parser_calls
        caller = sys._getframe(1)
        if caller.f_code is parse_cached and caller.f_back is not None:
            caller = caller.f_back
        if caller.f_code is removed_name_scan:
            parser_calls += 1
        if gate_probe.active:
            gate_probe.parsed.append(parsed_path(caller))
        return parse(*args, **kwargs)

    def trace_call(owner, name, phase, counts=None) -> contextlib.AbstractContextManager:
        fn = getattr(owner, name)

        def measured(*args, **kwargs) -> object:
            with commit_v2.PhaseLedger().phase(phase):
                result = fn(*args, **kwargs)
            if counts is not None:
                counts.append(len(result))
            return result

        return patch.object(owner, name, measured)

    raw_before = (repo / ".git" / "index").read_bytes()
    setattr(commit_v2, "PhaseLedger", profiler.ledger_class())
    token = ipc._op_cpu_secs_var.set([])
    try:
        profiler.start(sample)
        try:
            with contextlib.ExitStack() as instrumentation:
                instrumentation.enter_context(patch.object(commit_gates.ast, "parse", count_parse))
                instrumentation.enter_context(patch.object(
                    commit_v2, "import_closure_gate", gate_probe.wrap(commit_v2.import_closure_gate, profiler)))
                for owner, name, phase, counts in (
                    (commit_v2.session_claim_index, "lookup", "peer_claim_lookup", None),
                    (commit_v2, "_ignored_untracked", "ignored_untracked", None),
                    (commit_v2, "_expand_untracked_dirs", "expand_untracked_dirs", None),
                    (commit_gates, "_head_py_matching", "grep_importer_candidates", candidates),
                ):
                    if hasattr(owner, name):
                        instrumentation.enter_context(trace_call(owner, name, phase, counts))
                reply = commit_v2._handler(params, repo_root=repo / ".git")
        finally:
            profiler.finish()
    finally:
        ipc._op_cpu_secs_var.reset(token)
        setattr(commit_v2, "PhaseLedger", original)
        _restore_env()
    after = foreign_index(repo, params["paths"])
    head_after = _git(repo, "rev-parse", "HEAD").strip()
    committed = isinstance(reply, dict) and reply.get("committed") is True
    phases = profiler.rows()
    hook_rows = [row for row in phases if row["phase"].startswith(("hook", "git_hook"))]
    hook_process_ms = sum(row["process_ms"] for row in hook_rows)
    hook_spawns = sum(row["spawns"] for row in hook_rows)
    budgeted_ms = profiler.total_cpu - hook_process_ms
    return {
        "label": label,
        "tree": {"untracked": untracked, "modified": modified, "status_lines": dirty, "packed_py_blobs": packed_py, "v7_shape": v7_shape,
                 "head_tree": _git(repo, "rev-parse", f"{head_before}^{{tree}}").strip(), "delta_blobs": fx["delta_blobs"]},
        "pathspec": params["paths"],
        "importer_work": {"grep_candidates": candidates,
                          "removed_name_parser_calls": parser_calls},
        "gates": {"import_closure_gate": gate_probe.report()},
        "fixture_build_secs": build_secs,
        "committed": committed,
        "sha": head_after if head_after != head_before else None,
        "refusal": None if committed else (reply.get("refused") or reply.get("error") or reply) if isinstance(reply, dict) else repr(reply),
        "total": {
            "wall_ms": round(profiler.total_wall, 2),
            "process_ms": round(profiler.total_cpu, 2),
            "spawns": profiler.total_spawns,
            "budgeted_process_ms": round(budgeted_ms, 2),
            "budgeted_spawns": profiler.total_spawns - hook_spawns,
            "bar_ms": BAR_MS,
            "under_bar": committed and budgeted_ms < BAR_MS,
        },
        "phases": phases,
        "dominant": profiler.dominant(),
        "sampled_with_thread": sample,
        "hooks": {"installed": fx["hooks"], "fired": _hooks_fired(repo),
                  "process_ms": hook_process_ms, "spawns": hook_spawns, "phase_rows": hook_rows},
        "foreign_index": {
            "before": before,
            "after": after,
            "entries_unchanged": before["entries_sha256"] == after["entries_sha256"],
            "staged_deletions_unchanged": before["staged_deletions"] == after["staged_deletions"],
            "raw_index_unchanged": raw_before == (repo / ".git" / "index").read_bytes(),
        },
    }


def scaling(big: dict, control: dict) -> dict:
    """Process-ms and spawn deltas between the control tree and the example-game-repo-shaped tree."""
    d_cpu = big["total"]["process_ms"] - control["total"]["process_ms"]
    d_spawn = big["total"]["spawns"] - control["total"]["spawns"]
    ratio = big["total"]["process_ms"] / control["total"]["process_ms"] if control["total"]["process_ms"] else None
    per_phase = {}
    control_rows = {r["phase"]: r for r in control["phases"]}
    for row in big["phases"]:
        base = control_rows.get(row["phase"], {"process_ms": 0.0, "wall_ms": 0.0, "spawns": 0})
        per_phase[row["phase"]] = {
            "d_process_ms": round(row["process_ms"] - base["process_ms"], 2),
            "d_wall_ms": round(row["wall_ms"] - base["wall_ms"], 2),
            "d_spawns": row["spawns"] - base["spawns"],
        }
    worst = max(per_phase, key=lambda n: per_phase[n]["d_wall_ms"]) if per_phase else None
    return {
        "d_process_ms": round(d_cpu, 2),
        "d_spawns": d_spawn,
        "process_ratio": round(ratio, 2) if ratio is not None else None,
        "most_tree_scaled_phase": worst,
        "per_phase_delta": per_phase,
    }


@contextlib.contextmanager
def base_importer_search() -> Generator[None, None, None]:
    """Swap in the removed-name importer search as committed at HEAD (per-blob pack reads) for the profile."""
    import types

    from coordinator_core.ops.ceremony import commit_gates

    rel = "coordinator_core/ops/ceremony/commit_gates.py"
    source = _git(Path(__file__).resolve().parents[2], "show", f"HEAD:{rel}")
    module = types.ModuleType("coordinator_core.ops.ceremony._commit_gates_head")
    module.__package__ = "coordinator_core.ops.ceremony"
    module.__file__ = rel
    sys.modules[module.__name__] = module
    try:
        exec(compile(source, f"HEAD:{rel}", "exec"), module.__dict__)
        with patch.object(commit_gates, "_removed_names_dangling", module._removed_names_dangling):
            yield
    finally:
        sys.modules.pop(module.__name__, None)


def run(args: argparse.Namespace) -> dict:
    resolve_scratch_root()
    from coordinator_core.benchmarks.isolated_clone import mkdtemp_for_clone, rmtree_or_raise

    base = mkdtemp_for_clone(Path(__file__).resolve().parents[2], prefix="commit-v2-dirty-tree-")
    try:
        with fixture_settings_home(base), (base_importer_search() if args.base_importer else contextlib.nullcontext()):
            measure(base, "warmup", 5, 5, 0, args.v7_shape, False, tracked=5)
            tracked = max(args.modified, args.control_modified)
            sample = not args.no_stacks
            control = measure(base, "control", args.control_untracked, args.control_modified, args.packed_py, args.v7_shape, sample, tracked=tracked)
            big = measure(base, "example-game-repo", args.untracked, args.modified, args.packed_py, args.v7_shape, sample, tracked=tracked)
            comparisons = {}
            if args.comparisons:
                for label, packed, removal, options in (
                    ("no-peer-staging", args.packed_py, args.v7_shape, {"staged_peer": False}),
                    ("no-removal", args.packed_py, False, {}),
                    ("one-path", args.packed_py, args.v7_shape, {"path_count": 1}),
                    ("small-head", 50, args.v7_shape, {}),
                ):
                    comparisons[label] = measure(
                        base, label, args.untracked, args.modified, packed, removal, sample,
                        tracked=tracked, **options,
                    )
    finally:
        if not args.keep:
            rmtree_or_raise(base, label="commit-v2-dirty-tree")
    return {"control": control, "example-game-repo": big, "gates": big["gates"], "scaling": scaling(big, control),
            "comparisons": comparisons, "scratch": str(base) if args.keep else None}


def format_table(result: dict) -> str:
    lines = []
    for key in ("control", "example-game-repo"):
        r = result[key]
        t = r["total"]
        lines.append(
            f"[{r['label']}] untracked={r['tree']['untracked']} modified={r['tree']['modified']} committed={r['committed']} "
            f"process_ms={t['process_ms']} wall_ms={t['wall_ms']} spawns={t['spawns']} under_{int(BAR_MS)}ms={t['under_bar']}"
        )
        lines.append(f"  {'phase':34} {'wall_ms':>10} {'process_ms':>11} {'spawns':>7}")
        for p in r["phases"]:
            lines.append(f"  {p['phase']:34} {p['wall_ms']:10.1f} {p['process_ms']:11.1f} {p['spawns']:7d}")
        dom = r["dominant"]
        if dom:
            lines.append(f"  dominant: {dom['phase']} process_ms={dom['process_ms']} wall_ms={dom['wall_ms']} spawns={dom['spawns']}")
            for s in dom["top_stacks"]:
                lines.append(f"    {s['samples']:5d}x {s['stack']}")
    g = result["gates"]["import_closure_gate"]
    lines.append(f"import_closure_gate: process_ms={g['process_ms']} spawns={g['spawns']} parsed={len(g['parsed_paths'])} {g['parsed_paths']}")
    s = result["scaling"]
    lines.append(f"scaling: d_process_ms={s['d_process_ms']} d_spawns={s['d_spawns']} ratio={s['process_ratio']} most_tree_scaled={s['most_tree_scaled_phase']}")
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    declare_benchmark_origin()
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--json", action="store_true", help="print the result as one JSON document")
    ap.add_argument("--untracked", type=int, default=EXAMPLE_GAME_REPO_UNTRACKED)
    ap.add_argument("--modified", type=int, default=EXAMPLE_GAME_REPO_MODIFIED)
    ap.add_argument("--control-untracked", type=int, default=CONTROL_UNTRACKED)
    ap.add_argument("--control-modified", type=int, default=CONTROL_MODIFIED)
    ap.add_argument("--packed-py", type=int, default=5000, help="packed tracked .py blobs in HEAD")
    ap.add_argument("--v7-shape", action=argparse.BooleanOptionalAction, default=True, help="remove a test def and an imported name")
    ap.add_argument("--comparisons", action=argparse.BooleanOptionalAction, default=True, help="vary staging, removals, path count and packed HEAD size")
    ap.add_argument("--base-importer", action="store_true", help="profile the removed-name importer search as committed at HEAD (the pre-repair baseline)")
    ap.add_argument("--no-stacks", action="store_true", help="skip the stack sampler thread")
    ap.add_argument("--keep", action="store_true", help="keep the scratch trees")
    args = ap.parse_args(argv)
    try:
        result = run(args)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True, indent=2) if args.json else format_table(result))
    measurements = [result["example-game-repo"], result["control"], *result["comparisons"].values()]
    return 0 if all(row["committed"] and row["foreign_index"]["entries_unchanged"]
                    and row["foreign_index"]["staged_deletions_unchanged"] for row in measurements) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
