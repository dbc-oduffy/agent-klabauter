"""One whole `dispatch.land_run` landing of a recorded run, against added non-overlapping runs and agents.

    python coordinator_core/benchmarks/land_run_run_count_scaling.py --real-record <run_id> ...
        [--idle-runs N ...] [--session-agents N ...] [--case base|overlap|later-commits ...]
        [--repeats K] [--pins FILE] [--sites] [--json]

Each replay seeds a throwaway fixture repo (`land_run_leg_budget_profile`'s record seeding), then runs
the registered handler through the commit in a fresh interpreter. A row carries `process_time_ms` (own
plus child), `file_reads` (read-mode opens), `git_spawns`, `elapsed_s`, `legs`, `per_check` and
`verdict_digest`. Exit status is non-zero when `evaluate` reports any failure. `--idle-runs` and
`--session-agents` are crossed; 0 is always measured, `--repeats` times, to take the CPU spread. The
cases other than `base` are measured at 0 and 0. The live tree is only read.
"""

from __future__ import annotations

import argparse
import ast
import dataclasses
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from coordinator_core.benchmarks import declare_benchmark_origin, fixture_settings_home  # noqa: E402
from coordinator_core.benchmarks import land_run_leg_budget_profile as legprof  # noqa: E402
from coordinator_core.git.run import run_git  # noqa: E402

LIMIT_S = 30.0
REPLAY_CAP_S = 90.0
ZERO_REPEATS = 3
CASES = ("base", "overlap", "later-commits")
PINS_FILE = Path(__file__).resolve().parent / "tests" / "test_land_run_run_count_scaling.py"
PINS_NAME = "BASE_DIGESTS"
IDLE_KINDS = ("live", "halted", "resumed", "landed", "past-ttl", "stage-wait")
IDLE_TAG = "1d1e"
PEER_HALTED_SESSION = "0e000000-0000-4000-8000-000000000001"
PEER_LIVE_SESSION = "0e000000-0000-4000-8000-000000000002"
#: (digest key, module, function) captured during the landing
CHECKS = (
    ("unlanded_run_ids", "coordinator_core.ops.dispatch_emit.sibling_claims", "_unlanded_run_ids"),
    ("sibling_run_claims", "coordinator_core.ops.dispatch_emit.sibling_claims", "sibling_run_claims"),
    ("shared_dir_holds", "coordinator_core.ops.dispatch_emit.sibling_claims", "shared_dir_holds"),
    ("foreign_halted_withheld", "coordinator_core.ops.dispatch_emit.land_run", "foreign_halted_withheld"),
    ("co_declared_peer_holds", "coordinator_core.ops.dispatch_emit.peer_hunk_gate", "co_declared_peer_holds"),
    ("unproduced_hunks", "coordinator_core.ops.dispatch_emit.hunk_provenance", "unproduced_hunks"),
    ("out_of_ask_holds", "coordinator_core.ops.dispatch_emit.peer_hunk_gate", "out_of_ask_holds"),
    ("classify", "coordinator_core.ops.dispatch_emit.drift_attribution", "classify"),
    ("since_base_overlap", "coordinator_core.git.since_base_overlap", "check"),
    ("rollback_check", "coordinator_core.git.rollback_check", "find_exact_blob_rollbacks"),
)
OUTCOME_KEYS = ("committed", "refused", "already_landed", "outcome", "status", "parked")
_HEX = re.compile(r"\b[0-9a-f]{7,64}\b")
_STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|[+-]\d\d:\d\d)?")


# ---- fixture ----------------------------------------------------------------------------------


def idle_run_id(i: int, *, past_ttl: bool = False) -> str:
    """The id of the i-th added run; its stamp is minutes old, or thirty days old when `past_ttl`."""
    age = timedelta(days=30) if past_ttl else timedelta(minutes=5 + i % 90)
    stamp = (datetime.now(timezone.utc) - age).strftime("%Y%m%dT%H%M%S")
    return f"plan-{stamp}-{IDLE_TAG}{i:05x}"


def add_idle_runs(root: Path, count: int) -> list:
    """`count` runs in `root` sharing no path with any landing, cycling through `IDLE_KINDS`, each written
    by the engine's own record and index writers, with a manifest naming only its own path, a claim row and a
    parsed index entry. Returns `[(run_id, kind)]`."""
    from coordinator_core.ops.dispatch_emit import (
        halted_run, halted_withheld_index, live_run_index, requirements_ledger, run_token, stage_wait,
    )
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    deferring, record_claim = halted_run._deferring, halted_withheld_index.record_claim
    halted_run._deferring = lambda: False  # the deferred writer drops ops past its queue bound
    halted_withheld_index.record_claim = lambda *_a: None  # one table write after the loop, not one per marker
    out = []
    try:
        for i in range(count):
            kind = IDLE_KINDS[i % len(IDLE_KINDS)]
            run_id = idle_run_id(i, past_ttl=kind == "past-ttl")
            own = f"idle/r{i}/m.py"
            sizing_rel = f"state/sizings/idle-{i}.yaml"
            record = root / RECORD_DIR_ROOT / run_id
            record.mkdir(parents=True, exist_ok=True)
            requirements_ledger._write_run(record, {"run_id": run_id, "sizing_rel": sizing_rel})
            (record / "manifest.json").write_text(json.dumps({"rows": [{"id": "I1", "writes": [own]}]}), encoding="utf-8")
            if kind == "live":
                run_token.mint(
                    root, run_id, f"run-idle-{i}.mjs", session_id=f"{i:08x}-0000-4000-8000-0000000000d1",
                    sizing_rel=sizing_rel,
                )
                live_run_index.claim(root, run_id, [own], ended=lambda _rid: False)
            elif kind == "stage-wait":
                stage_wait.park(root, run_id, [idle_run_id(i + 1)], [own])
            else:
                status = {"resumed": halted_run.STATUS_RESUMED, "landed": halted_run.STATUS_LANDED}.get(kind, halted_run.STATUS_HALTED)
                halted_run._write(record, {"status": status, "run_artifacts": {"withheld": {own: "idle"}}})
                if status != halted_run.STATUS_HALTED:
                    halted_withheld_index.remove_run(root, run_id)
            out.append((run_id, kind))
    finally:
        halted_run._deferring, halted_withheld_index.record_claim = deferring, record_claim
    halted_withheld_index.record_claims(root, [run_id for run_id, _kind in out])
    halted_withheld_index.entries(root)  # parse cache warm, as on a live box; also at count 0, so cells stay alike
    return out


def add_session_agents(root: Path, session_id: str, count: int) -> None:
    """Append `count` agents to the session's dispatched-agents.txt, each with an owner pointer and a touch
    sink naming a path no landing holds."""
    from coordinator_core.session import core, touch_record

    if not count:
        return
    hub = Path(core.sessions_dir(str(root)))
    (hub / session_id).mkdir(parents=True, exist_ok=True)
    rows = []
    for i in range(count):
        agent_id = f"aidle{i:011x}"
        agent_dir = hub / ".agents" / agent_id
        agent_dir.mkdir(parents=True, exist_ok=True)
        (agent_dir / "em-session-id.txt").write_text(session_id + "\n", encoding="utf-8")
        touch_record.append_event(
            touch_record.sink_path(agent_dir), session_id=session_id, agent_id=agent_id,
            verb=touch_record.VERB_TOUCH, path=f"idle/agents/a{i}.txt", kind="w",
        )
        rows.append(f"{agent_id}\tcoordinator:executor\n")
    with open(hub / session_id / "dispatched-agents.txt", "a", encoding="utf-8") as fh:
        fh.write("".join(rows))


def landing_paths(root: Path, run_id: str) -> list:
    """The paths the run's record says it lands: measured blobs, doc writes and manifest row writes."""
    state = root / "state" / "warp" / run_id
    manifest = legprof._json_of(state / "manifest.json")
    found = set(legprof._json_of(state / "measured-rev.json").get("blobs") or {})
    found.update(manifest.get("doc_writes") or [])
    for row in manifest.get("rows") or []:
        if isinstance(row, dict):
            found.update(row.get("writes") or [])
    return sorted(p for p in found if isinstance(p, str) and p and not p.startswith(("state/warp/", "scratch/")))


def add_overlapping_runs(root: Path, paths: list) -> dict:
    """One halted run withholding the first of `paths` and one live run of a live peer declaring the last,
    both written by the engine's writers. Returns `{run_id: placeholder}`."""
    from coordinator_core.ops.dispatch_emit import halted_run, live_run_index, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
    from coordinator_core.session import core as session_core

    stamp = (datetime.now(timezone.utc) - timedelta(minutes=30)).strftime("%Y%m%dT%H%M%S")
    halted_id, live_id = f"plan-{stamp}-aaaaaa", f"plan-{stamp}-bbbbbb"
    halted = root / RECORD_DIR_ROOT / halted_id
    halted.mkdir(parents=True, exist_ok=True)
    (halted / "run.json").write_text(json.dumps({"run_id": halted_id}), encoding="utf-8")
    (halted / "manifest.json").write_text(json.dumps({"rows": [{"id": "H1", "writes": [paths[0]]}]}), encoding="utf-8")
    deferring = halted_run._deferring
    halted_run._deferring = lambda: False
    try:
        halted_run._write(halted, {"status": halted_run.STATUS_HALTED, "run_artifacts": {"withheld": {paths[0]: "overlap"}}})
    finally:
        halted_run._deferring = deferring
    live = root / RECORD_DIR_ROOT / live_id
    live.mkdir(parents=True, exist_ok=True)
    sizing_rel, plan_rel = "state/sizings/overlap-live.yaml", "docs/plans/overlap-live.md"
    legprof._write(root, sizing_rel, f"plan: {plan_rel}\ndeliverable_id: overlap-live\n")
    legprof._write(root, plan_rel, f"# live\n\n## Tasks\n\n```yaml plan-tasks\n- id: L1\n  title: live\n  writes:\n    - {paths[-1]}\n```\n")
    (live / "run.json").write_text(json.dumps({"run_id": live_id, "sizing_rel": sizing_rel}), encoding="utf-8")
    (live / "manifest.json").write_text(json.dumps({"rows": [{"id": "L1", "writes": [paths[-1]]}]}), encoding="utf-8")
    session_core.init(PEER_LIVE_SESSION, cwd=str(root))
    run_token.mint(root, live_id, "run-overlap-live.mjs", session_id=PEER_LIVE_SESSION, sizing_rel=sizing_rel)
    live_run_index.claim(root, live_id, [paths[-1]], ended=lambda _rid: False)
    return {halted_id: "<overlap-halted>", live_id: "<overlap-live>"}


def add_later_commits(root: Path, paths: list) -> tuple:
    """Two foreign commits after the run base on two landing paths: one adds a line the worktree lacks
    (dropped by the landing), one adds the first half of the worktree's lines (kept). Returns the two paths."""
    present = [p for p in paths if (root / p).is_file() and p.endswith(".py")] or [p for p in paths if (root / p).is_file()]
    if len(present) < 2:
        raise RuntimeError(f"later-commits needs two landing paths in the worktree, found {present}")
    dropped, kept = present[0], present[-1]
    for rel, make in (
        (dropped, lambda data: data + b"\n# foreign line the landing drops\n"),
        (kept, lambda data: b"".join(data.splitlines(keepends=True)[: max(1, len(data.splitlines()) // 2)])),
    ):
        target = root / rel
        mine = target.read_bytes()
        target.write_bytes(make(mine))
        for args in (["add", "-f", "--", rel], ["commit", "-q", "-m", f"foreign change to {rel}", "--", rel]):
            done = run_git(args, cwd=str(root))
            if not done.ok:
                raise RuntimeError(f"git {args[0]} failed in {root}: {done.stderr}")
        target.write_bytes(mine)
    return dropped, kept


# ---- the measured interpreter -----------------------------------------------------------------


def normalise(value: object, names: dict) -> object:
    """`value` as JSON data with run ids named by `names`, shas and timestamps masked, sets sorted."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        value = dataclasses.asdict(value)
    if isinstance(value, dict):
        return {str(normalise(k, names)): normalise(v, names) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (set, frozenset)):
        return sorted((normalise(v, names) for v in value), key=json.dumps)
    if isinstance(value, (list, tuple)):
        return [normalise(v, names) for v in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    text = str(value).replace("\\", "/")
    for old, new in names.items():
        text = text.replace(old, new)
    return _HEX.sub("<sha>", _STAMP.sub("<time>", text))


def claims_landing(root: Path, run_id: str, paths: list) -> bool:
    """True when any of the run's records names one of `paths`. Reads the files, never the code under test."""
    record = root / "state" / "warp" / run_id
    texts = []
    for name in ("halted.json", "manifest.json", "kept.json", "own-edits.jsonl", "write_prints.json"):
        if (record / name).is_file():
            texts.append((record / name).read_text(encoding="utf-8", errors="replace"))
    sizing = legprof._json_of(record / "run.json").get("sizing_rel")
    if isinstance(sizing, str) and (root / sizing).is_file():
        found = re.search(r"^plan:\s*(\S+)", (root / sizing).read_text(encoding="utf-8"), re.M)
        if found and (root / found.group(1)).is_file():
            texts.append((root / found.group(1)).read_text(encoding="utf-8", errors="replace"))
    blob = "\n".join(texts)
    return any(p in blob for p in paths)


def digest_of(verdicts: dict) -> str:
    return hashlib.sha256(json.dumps(verdicts, sort_keys=True).encode("utf-8")).hexdigest()


class _Counts:
    reads = 0
    spawns = 0
    armed = False
    sites: dict = {}


def _read_mode(args: tuple) -> bool:
    mode, flags = (args + (None, None, None))[1:3]
    if isinstance(mode, str):
        return not any(c in mode for c in "wax+")
    return not (isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR))


def _caller_site() -> str:
    frame = sys._getframe(2)
    while frame is not None:
        name = frame.f_code.co_filename.replace("\\", "/")
        if "/coordinator_core/" in name and "/benchmarks/" not in name:
            return f"{name.split('/coordinator_core/', 1)[1]}:{frame.f_code.co_name}"
        frame = frame.f_back
    return "other"


def _install_counters(sites: bool) -> None:
    def audit(event: str, args: tuple) -> None:
        if _Counts.armed and event == "open" and _read_mode(args):
            _Counts.reads += 1
            if sites:
                site = _caller_site()
                _Counts.sites[site] = _Counts.sites.get(site, 0) + 1

    real_init = subprocess.Popen.__init__

    def init(self, *a, **k) -> None:
        if _Counts.armed and legprof._git_command(a[0] if a else k.get("args")) is not None:
            _Counts.spawns += 1
        real_init(self, *a, **k)

    sys.addaudithook(audit)
    subprocess.Popen.__init__ = init


def _install_captures(captured: dict, per_check: dict) -> None:
    import importlib

    for key, module_name, func_name in CHECKS:
        real = getattr(importlib.import_module(module_name), func_name)

        def wrapper(*a, _real=real, _key=key, **k) -> object:
            reads, spawns = _Counts.reads, _Counts.spawns
            row = per_check.setdefault(_key, {"calls": 0, "file_reads": 0, "git_spawns": 0})
            try:
                result = _real(*a, **k)
                captured.setdefault(_key, []).append(result)
                return result
            except BaseException as exc:
                captured.setdefault(_key, []).append(f"raised:{type(exc).__name__}")
                raise
            finally:
                row["calls"] += 1
                row["file_reads"] += _Counts.reads - reads
                row["git_spawns"] += _Counts.spawns - spawns

        for module in list(sys.modules.values()):
            if getattr(module, "__name__", "").startswith("coordinator_core"):
                for attr, value in list(vars(module).items()):
                    if value is real:
                        setattr(module, attr, wrapper)


def verdicts_of(root: Path, paths: list, captured: dict, reply: object, names: dict) -> dict:
    """The digest input: per check the distinct normalised return values, and the op outcome."""
    out: dict = {}
    for key, _module, _func in CHECKS:
        results = captured.get(key, [])
        if key == "unlanded_run_ids":
            results = [[r for r in found if claims_landing(root, r, paths)] if isinstance(found, list) else found for found in results]
        out[key] = sorted({json.dumps(normalise(r, names), sort_keys=True) for r in results})
    reply = reply if isinstance(reply, dict) else {"outcome": str(reply)}
    outcome = {k: reply[k] for k in OUTCOME_KEYS if k in reply}
    for key in ("withheld", "held", "provenance", "findings"):
        if reply.get(key):
            outcome[key] = reply[key]
    out["outcome"] = normalise(outcome, names)
    return out


def worker(spec_file: Path) -> int:
    """Run one landing of the seeded fixture `spec_file` names and write its row to `spec["out"]`."""
    spec = json.loads(spec_file.read_text(encoding="utf-8"))
    root, params, out = Path(spec["root"]), spec["params"], Path(spec["out"])
    from coordinator_core import ipc
    from coordinator_core.ops.dispatch_emit import land_run

    land_run._launch_close_job = lambda *a, **k: True
    handler = ipc._REGISTRY["dispatch.land_run"]
    captured: dict = {}
    per_check: dict = {}
    _install_counters(spec.get("sites", False))
    _install_captures(captured, per_check)
    reply_box: list = []
    started = time.monotonic()
    cpu0 = os.times()

    def cpu_ms() -> float:
        now = os.times()
        return round(sum(now[:4]) * 1000.0 - sum(cpu0[:4]) * 1000.0, 1)

    def abandon() -> None:
        _Counts.armed = False
        out.write_text(json.dumps({
            "timeout": True, "process_time_ms": cpu_ms(), "file_reads": _Counts.reads, "git_spawns": _Counts.spawns,
            "elapsed_s": round(time.monotonic() - started, 2), "per_check": per_check, "legs": {}, "outcome": "timeout",
            "verdict_digest": None, "sites": _Counts.sites,
        }), encoding="utf-8")
        os._exit(0)

    watchdog = threading.Timer(spec.get("cap_s", REPLAY_CAP_S), abandon)
    watchdog.daemon = True
    watchdog.start()

    def call(clone: Path, _base: str) -> dict:
        _Counts.armed = True
        try:
            reply = handler(dict(params), repo_root=clone / ".git")
        finally:
            _Counts.armed = False
        reply_box.append(reply)
        return reply

    rows = legprof.profile_land(root, params["run_base_sha"], attribute=False, call=call, legs=True)
    elapsed = time.monotonic() - started
    watchdog.cancel()
    whole = rows[0]
    reply = reply_box[0] if reply_box else {"outcome": whole.attribution.get("outcome"), "error": whole.attribution.get("error")}
    verdicts = verdicts_of(root, spec["paths"], captured, reply, {**spec["names"], str(root): "<root>", os.path.realpath(root): "<root>"})
    legs = {
        r.axis[len(legprof.LEG_AXIS_PREFIX):]: {"process_time_ms": r.process_time_ms, "spawns": r.spawns, "reads": r.reads}
        for r in rows if r.axis.startswith(legprof.LEG_AXIS_PREFIX) and r.attribution.get("measured")
    }
    out.write_text(json.dumps({
        "timeout": False, "process_time_ms": whole.process_time_ms, "file_reads": _Counts.reads,
        "git_spawns": _Counts.spawns, "elapsed_s": round(elapsed, 2), "legs": legs, "per_check": per_check,
        "outcome": whole.attribution.get("outcome"), "error": str(whole.attribution.get("error"))[:600],
        "verdict_digest": digest_of(verdicts), "verdicts": verdicts, "sites": _Counts.sites,
    }), encoding="utf-8")
    return 0


# ---- orchestration ----------------------------------------------------------------------------


def replay(source_root: Path, run_id: str, case: str, idle: int, agents: int, *, sites: bool = False,
           cap_s: float = REPLAY_CAP_S) -> dict:
    """Seed one fixture for `run_id` and measure its landing in a fresh interpreter. Returns the row."""
    from coordinator_core.benchmarks.isolated_clone import rmtree_or_raise
    from coordinator_core.session import core as session_core
    from coordinator_core.benchmarks.isolated_clone import mkdtemp_for_clone

    saved = dict(os.environ)
    try:
        declare_benchmark_origin()
        legprof._bind_session()
        params = legprof.real_record_params(source_root, run_id)
        with ExitStack() as stack:
            workdir = mkdtemp_for_clone(Path(__file__).resolve().parents[2], prefix="lrcs-")
            stack.callback(rmtree_or_raise, workdir, label="land-run-run-count-scaling")
            stack.enter_context(fixture_settings_home(workdir))
            clone = legprof.enter_record_fixture(stack, source_root, params, prefix="lrcs", label="land_run run-count")
            legprof.seed_real_record(source_root, clone, run_id, stack)
            legprof.align_expected_branch(clone, params, source_root)
            session_core.init(legprof.SELF, cwd=str(clone))
            paths = landing_paths(clone, run_id)
            names: dict = {}
            add_idle_runs(clone, idle)
            add_session_agents(clone, legprof.SELF, agents)
            if case == "overlap":
                names = add_overlapping_runs(clone, paths)
            elif case == "later-commits":
                add_later_commits(clone, paths)
            legprof.seed_parse_verdicts(clone)
            spec_file, out = workdir / "spec.json", workdir / "row.json"
            spec_file.write_text(json.dumps({
                "root": str(clone), "params": params, "paths": paths, "names": names, "out": str(out),
                "sites": sites, "cap_s": cap_s,
            }), encoding="utf-8")
            done = subprocess.run(
                [sys.executable, str(Path(__file__).resolve()), "--worker", str(spec_file)],
                cwd=str(clone), capture_output=True, text=True, timeout=cap_s + 60.0,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if not out.is_file():
                raise RuntimeError(f"replay worker wrote no row (rc={done.returncode}): {done.stderr[-2000:]}")
            row = json.loads(out.read_text(encoding="utf-8"))
    finally:
        os.environ.clear()
        os.environ.update(saved)
    return {"record": run_id, "case": case, "idle_runs": idle, "session_agents": agents, **row}


def plan_replays(records: list, idles: list, agents: list, cases: list, repeats: int) -> list:
    """`[(record, case, idle, agents)]`: the zero cell `repeats` times, every other crossed cell once,
    and each non-base case once at zero."""
    out = []
    cells = [(i, a) for i in sorted({0, *idles}) for a in sorted({0, *agents})]
    for record in records:
        for case in cases:
            if case != "base":
                out.append((record, case, 0, 0))
                continue
            for idle, agent in cells:
                out.extend([(record, case, idle, agent)] * (repeats if (idle, agent) == (0, 0) else 1))
    return out


def load_pins(pins_file: Path) -> dict:
    """The `BASE_DIGESTS` literal of `pins_file` (`{"<record>|<case>": digest}`), {} when absent."""
    if not pins_file.is_file():
        return {}
    for node in ast.parse(pins_file.read_text(encoding="utf-8")).body:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        if any(getattr(t, "id", "") == PINS_NAME for t in targets):
            return ast.literal_eval(node.value)
    return {}


def evaluate(rows: list, pins: dict, *, limit_s: float = LIMIT_S) -> list:
    """The failures in `rows`: a replay past `limit_s`, a verdict digest off its pin, and, per record and
    case, file reads or git spawns that differ between cells or CPU outside the zero cell's repeat spread."""
    failures = []
    groups: dict = {}
    for row in rows:
        groups.setdefault((row["record"], row["case"]), []).append(row)
        where = f"{row['record']} {row['case']} idle={row['idle_runs']} agents={row['session_agents']}"
        if row["timeout"] or row["elapsed_s"] > limit_s:
            failures.append(f"{where}: elapsed {row['elapsed_s']}s past {limit_s}s")
        if row["timeout"]:
            continue
        pin = pins.get(f"{row['record']}|{row['case']}")
        if row["verdict_digest"] != pin:
            failures.append(f"{where}: verdict digest {row['verdict_digest']} differs from pinned {pin}")
    for (record, case), group in groups.items():
        zero = [r for r in group if not r["idle_runs"] and not r["session_agents"]]
        for key in ("file_reads", "git_spawns"):
            seen = {(r["idle_runs"], r["session_agents"]): r[key] for r in group if not r["timeout"]}
            if len(set(seen.values())) > 1:
                failures.append(f"{record} {case}: {key} differ between counts: {sorted(seen.items())}")
        times = [r["process_time_ms"] for r in zero]
        if not times:
            continue
        low, high = min(times), max(times)
        spread = high - low
        for r in group:
            if r not in zero and not low - spread <= r["process_time_ms"] <= high + spread:
                failures.append(
                    f"{record} {case} idle={r['idle_runs']} agents={r['session_agents']}: CPU {r['process_time_ms']}ms "
                    f"outside {low}..{high}ms by more than the {round(spread, 1)}ms spread"
                )
    return failures


def main(argv: list) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--real-record", action="append", default=[])
    parser.add_argument("--idle-runs", action="append", type=int, default=[])
    parser.add_argument("--session-agents", action="append", type=int, default=[])
    parser.add_argument("--case", action="append", choices=CASES, default=[])
    parser.add_argument("--repeats", type=int, default=ZERO_REPEATS)
    parser.add_argument("--source-repo", type=Path, default=_REPO)
    parser.add_argument("--pins", type=Path, default=PINS_FILE)
    parser.add_argument("--sites", action="store_true", help="count reads per calling function (distorts CPU)")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--worker", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.worker:
        return worker(args.worker)
    if not args.real_record:
        parser.error("--real-record is required")
    rows = []
    for record, case, idle, agents in plan_replays(
        args.real_record, args.idle_runs, args.session_agents, args.case or list(CASES), args.repeats
    ):
        try:
            row = replay(args.source_repo, record, case, idle, agents, sites=args.sites)
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            print(f"replay failed: {record} {case} idle={idle} agents={agents}: {exc}", file=sys.stderr)
            return 2
        rows.append(row)
        print(
            f"{record} {case} idle={idle} agents={agents} cpu={row['process_time_ms']} reads={row['file_reads']} "
            f"git={row['git_spawns']} elapsed={row['elapsed_s']} outcome={row['outcome']}", file=sys.stderr, flush=True,
        )
    failures = evaluate(rows, load_pins(args.pins))
    if args.json:
        print(json.dumps({"rows": rows, "failures": failures}, indent=2))
    else:
        for failure in failures:
            print(f"FAIL {failure}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
