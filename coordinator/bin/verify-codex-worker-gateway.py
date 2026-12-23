#!/usr/bin/env python3
"""verify-codex-worker-gateway -- drive the installed Codex runner through the budget-gateway contract.

Resolves the installed engine (settings-home door pointer, else this script's own checkout), prints the
sha256 of its coordinator_core/codex_runner/workflow.py as the serving fingerprint, then runs
`headless.execute` -> `run_agent` for the capped child, the stall retry, a missing gateway, an unusable
gateway, an ordinary uncapped launch and a same-fire replay. Only the native process edge (auth
preflight, binary resolution, the spawn itself) is replaced; the gateway binding is the engine's own.
Exit 0 only when every scenario reports its expected status.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import http.server
import importlib.util
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace

EXPECTED = {
    "capped_child": "ok",
    "retry": "ok",
    "missing_gateway": "refused_before_spawn",
    "unusable_gateway": "refused_before_spawn",
    "uncapped": "ok",
    "same_fire_replay": "ok",
}
WEBSOCKETS_OFF = "model_providers.local_fixture.supports_websockets=false"
_GATEWAY_ENV = (
    "COORDINATOR_PAIR_BUDGET_ID", "COORDINATOR_LOOPBACK_FIXTURE_URL", "COORDINATOR_PROVIDER_EVIDENCE_DIR",
    "COORDINATOR_CODEX_WORKER_POLICY_FILE", "COORDINATOR_CODEX_VERIFY_POLICY_FILE",
    "COORDINATOR_CODEX_WORKER_GIT_CONFIG", "COORDINATOR_CODEX_LANDING_LOCK",
)
_SCRIPT = (
    "export const meta={name:'verify-codex-worker-gateway'};\n"
    "let probe;\n"
    "try { probe = {ok: true, value: await agent('gateway probe', {label: 'probe'})}; }\n"
    "catch (e) { probe = {ok: false, error: String((e && e.message) || e)}; }\n"
    "return {probe};\n"
)


class VerifyError(RuntimeError):
    """The installed engine cannot be located or loaded; no scenario ran."""


def _load_by_path(name: str, path: Path) -> object:
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _is_engine(root: Path) -> bool:
    return (root / "coordinator_core" / "codex_runner" / "workflow.py").is_file()


def _is_stamped(root: Path) -> bool:
    stamp = root / "coordinator_core" / "_engine_stamp"
    return stamp.is_file() and stamp.stat().st_size > 0


def resolve_engine_root(explicit: str | None = None) -> tuple[Path, bool]:
    """Return (engine root, stamped). An explicit root is taken as given; the default ladder demands a stamp."""
    if explicit:
        root = Path(explicit).resolve()
        if not _is_engine(root):
            raise VerifyError(f"not an engine root (no coordinator_core/codex_runner/workflow.py): {root}")
        return root, _is_stamped(root)
    own = Path(__file__).resolve().parents[2]
    candidates: list[Path] = []
    if (own / "coordinator_core" / "_settings_home.py").is_file():
        home = _load_by_path("_verify_settings_home", own / "coordinator_core" / "_settings_home.py").settings_home()
        pointer = home / "bin" / "door.engine-root.txt"
        if pointer.is_file():
            candidates.append(Path(pointer.read_text(encoding="utf-8").strip()))
    candidates.append(own)
    for candidate in candidates:
        if _is_engine(candidate) and _is_stamped(candidate):
            return candidate.resolve(), True
    raise VerifyError("no stamped installed engine root found via settings-home door.engine-root.txt or this checkout")


def _import_engine(root: Path) -> tuple[object, object]:
    """Import the runner and headless modules from `root`; refuse a module served from anywhere else."""
    existing = sys.modules.get("coordinator_core")
    if existing is None or not Path(getattr(existing, "__file__", "") or "/").resolve().is_relative_to(root):
        if existing is not None:
            raise VerifyError(f"coordinator_core already imported from {existing.__file__}, not {root}")
        sys.path.insert(0, str(root))
    from coordinator_core.codex_runner import workflow
    from coordinator_core.ops.workflow_fire import headless

    served = Path(workflow.__file__).resolve()
    if not served.is_relative_to(root):
        raise VerifyError(f"serving workflow.py {served} is outside the engine root {root}")
    return workflow, headless


def fingerprint(root: Path) -> str:
    return hashlib.sha256((root / "coordinator_core" / "codex_runner" / "workflow.py").read_bytes()).hexdigest()


class Gateway:
    """A 127.0.0.1 listener answering HEAD /cap-ready with 204 and an X-Allocation header."""

    def __init__(self, allocation: str) -> None:
        outer = self
        self.allocation = allocation

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_HEAD(self) -> None:
                self.send_response(204 if self.path == "/cap-ready" else 404)
                self.send_header("X-Allocation", outer.allocation)
                self.end_headers()

            def log_message(self, fmt: str, *args: object) -> None:
                return

        self._server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}/v1"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()


def _dead_endpoint() -> str:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    return f"http://127.0.0.1:{port}/v1"


class Harness:
    """Runs one `headless.execute` fire per call with the native process edge replaced by a recorder."""

    def __init__(self, workflow: object, headless: object, scratch: Path) -> None:
        self.workflow, self.headless, self.scratch = workflow, headless, scratch
        self.repo = scratch / "repo"
        self.repo.mkdir()
        self.evidence = scratch / "evidence"
        self.evidence.mkdir()
        self.policy = scratch / "worker-policy.json"
        self.policy.write_text(json.dumps({":root": "deny", str(self.evidence.resolve()): "deny"}), encoding="utf-8")
        self.fires = 0
        self.spawns: list[list[str]] = []
        self.on_spawn_calls: list[int] = []
        self.stall_first = False
        self.fire_start = 0

    def _native_spawn(self, argv: list[str], prompt: str, *, env: object, repo_root: object, artifact_dir: Path,
                      backend: object, options: object, parent_session_id: object, timeout_s: float,
                      on_spawn: object, stdout: object, stderr: object, request_id: object = None,
                      fire_id: object = None, on_native_thread: object = None, stall_window_s: object = None,
                      on_native_command: object = None, usage_owner_session_id: object = None,
                      usage_meter: object = None) -> SimpleNamespace:
        self.spawns.append(list(argv))
        if on_spawn:
            on_spawn(os.getpid())
        if self.stall_first and len(self.spawns) - self.fire_start == 1:
            raise self.workflow.StageStalled("verify: simulated silent child")
        Path(artifact_dir, "last.txt").write_text("gateway-probe-ok", encoding="utf-8")
        return SimpleNamespace(pid=os.getpid(), returncode=0)

    @contextlib.contextmanager
    def _edge(self) -> object:
        from coordinator_core.warm import sandboxed_spawn

        wf = self.workflow
        replaced = {
            "preflight_auth": lambda **kw: None,
            "resolve_codex": lambda **kw: ["codex"],
            "shape_codex_child": lambda *a, **kw: None,
            "writeback_codex_auth": lambda *a, **kw: None,
            "_run_admitted": self._native_spawn,
            "_save_process": lambda *a, **kw: {},
            "_record_execution": lambda *a, **kw: None,
            "_halt_on_model_mismatch": lambda *a, **kw: None,
            "spawn_collector": lambda *a, **kw: SimpleNamespace(wait=lambda timeout=None: 0, returncode=0),
            "_STALL_BACKOFF_BASE_S": 0.01,
        }
        saved = {name: getattr(wf, name) for name in replaced}
        saved_sandbox = sandboxed_spawn.caller_is_sandboxed
        for name, value in replaced.items():
            setattr(wf, name, value)
        sandboxed_spawn.caller_is_sandboxed = lambda: False
        try:
            yield
        finally:
            for name, value in saved.items():
                setattr(wf, name, value)
            sandboxed_spawn.caller_is_sandboxed = saved_sandbox

    def fire(self, *, owner=None, endpoint=None, binding=None, capped=True, fire_id="verify-fire",
             stall_first=False) -> dict:
        """One fire. `binding` is the budget-gateway.json body or None; returns the probe outcome and edge counts."""
        self.fires += 1
        case = self.scratch / f"fire-{self.fires}"
        artifacts = case / "artifacts"
        artifacts.mkdir(parents=True)
        (artifacts / "start").touch()
        script = case / "run.mjs"
        script.write_text(_SCRIPT, encoding="utf-8")
        record = case / "record.json"
        record.write_text(json.dumps({
            "fire_id": fire_id, "script_path": str(script),
            "script_sha256": hashlib.sha256(script.read_bytes()).hexdigest(),
            "repo_root": str(self.repo), "artifact_dir": str(artifacts), "backend": "codex",
            "journal_path": str(artifacts / "journal.jsonl"), "timeout_s": 60,
        }), encoding="utf-8")
        gateway_file = self.evidence / "budget-gateway.json"
        gateway_file.unlink(missing_ok=True)
        if binding is not None:
            gateway_file.write_text(json.dumps(binding), encoding="utf-8")
        env = {name: None for name in _GATEWAY_ENV}
        if capped:
            env["COORDINATOR_PROVIDER_EVIDENCE_DIR"] = str(self.evidence.resolve())
            env["COORDINATOR_CODEX_WORKER_POLICY_FILE"] = str(self.policy.resolve())
        if owner is not None:
            env["COORDINATOR_PAIR_BUDGET_ID"] = owner
        if endpoint is not None:
            env["COORDINATOR_LOOPBACK_FIXTURE_URL"] = endpoint
        before_spawns, before_calls = len(self.spawns), len(self.on_spawn_calls)
        self.stall_first, self.fire_start = stall_first, before_spawns

        def runner(prompt: str, options: dict, **kwargs: object) -> object:
            kwargs.setdefault("on_spawn", self.on_spawn_calls.append)
            return self.workflow.run_agent(prompt, {**options, "stallWindowS": 1.0}, **kwargs)

        saved_env = {name: os.environ.get(name) for name in env}
        for name, value in env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        try:
            with self._edge():
                done = self.headless.execute(record, agent_runner=runner, terminal_runner=lambda *a: {})
        finally:
            self.stall_first = False
            for name, value in saved_env.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
        probe = (done.get("result") or {}).get("probe") or {}
        return {
            "exit_code": done.get("exit_code"), "ok": probe.get("ok") is True, "error": probe.get("error"),
            "native_spawns": len(self.spawns) - before_spawns,
            "on_spawn_calls": len(self.on_spawn_calls) - before_calls,
            "argv": [a for argv in self.spawns[before_spawns:] for a in argv],
            "argvs": self.spawns[before_spawns:],
        }


def _bound(argv: list[str], endpoint: str) -> bool:
    return WEBSOCKETS_OFF in argv and "model_providers.local_fixture.base_url=" + json.dumps(endpoint) in argv


def _gateway_args(argv: list[str]) -> list[str]:
    return [arg for arg in argv if "local_fixture" in arg]


def _refused(outcomes: list[dict], marker: str) -> tuple[bool, str]:
    for outcome in outcomes:
        if outcome["ok"] or marker not in (outcome["error"] or ""):
            return False, f"not refused with {marker!r}: {outcome['error']!r}"
        if outcome["native_spawns"] or outcome["on_spawn_calls"]:
            return False, "native spawn or on_spawn fired before the refusal"
    return True, f"{len(outcomes)} refusal(s), native_spawns=0, on_spawn_calls=0"


def run_scenarios(harness: Harness) -> dict:
    results: dict[str, dict] = {}
    owner = "verify-alloc-A"

    def capped(gateway: Gateway, **kw: object) -> dict:
        return harness.fire(owner=owner, endpoint=gateway.url,
                            binding={"endpoint": gateway.url, "allocation": owner}, **kw)

    gateway = Gateway(owner)
    try:
        one = capped(gateway)
        good = one["ok"] and one["native_spawns"] == 1 and one["on_spawn_calls"] == 1 and _bound(one["argv"], gateway.url)
        results["capped_child"] = {"status": "ok" if good else "FAIL", "detail": {
            k: one[k] for k in ("ok", "error", "native_spawns", "on_spawn_calls")} | {
            "bound_to_issued_gateway": _bound(one["argv"], gateway.url)}}

        stalled = capped(gateway, stall_first=True)
        good = (stalled["ok"] and stalled["native_spawns"] == 2
                and all(_bound(argv, gateway.url) for argv in stalled["argvs"]))
        results["retry"] = {"status": "ok" if good else "FAIL", "detail": {
            k: stalled[k] for k in ("ok", "error", "native_spawns", "on_spawn_calls")} | {
            "every_attempt_bound": all(_bound(argv, gateway.url) for argv in stalled["argvs"])}}

        replay_a = capped(gateway, fire_id="verify-replay-fire")
        replay_b = capped(gateway, fire_id="verify-replay-fire")
        issued = gateway.url
        gateway.close()
        gateway = None
        replay_c = harness.fire(owner=owner, endpoint=issued, binding={"endpoint": issued, "allocation": owner},
                                fire_id="verify-replay-fire")
    finally:
        if gateway is not None:
            gateway.close()
    same = (replay_a["ok"] and replay_b["ok"] and replay_b["native_spawns"] == 1
            and _gateway_args(replay_a["argv"]) == _gateway_args(replay_b["argv"]) != [])
    gone, why = _refused([replay_c], "gateway unavailable")
    results["same_fire_replay"] = {"status": "ok" if same and gone else "FAIL", "detail": {
        "replay_matches_first": same, "replay_after_gateway_gone": why}}

    live = Gateway(owner)
    try:
        missing = [
            harness.fire(owner=owner),
            harness.fire(owner=owner, endpoint=live.url),
            harness.fire(endpoint=live.url, binding={"endpoint": live.url, "allocation": owner}),
        ]
    finally:
        live.close()
    ok, why = _refused(missing, "capped worker")
    results["missing_gateway"] = {"status": "refused_before_spawn" if ok else "FAIL", "detail": why}

    wrong = Gateway("verify-alloc-OTHER")
    dead = _dead_endpoint()
    try:
        unusable = [
            harness.fire(owner=owner, endpoint=wrong.url, binding={"endpoint": wrong.url, "allocation": owner}),
            harness.fire(owner=owner, endpoint=dead, binding={"endpoint": dead, "allocation": owner}),
            harness.fire(owner=owner, endpoint=wrong.url, binding={"endpoint": wrong.url, "allocation": "stale"}),
        ]
    finally:
        wrong.close()
    ok, why = _refused(unusable, "capped worker gateway unavailable")
    results["unusable_gateway"] = {"status": "refused_before_spawn" if ok else "FAIL", "detail": why}

    plain = harness.fire(capped=False)
    clean = not any("local_fixture" in a or WEBSOCKETS_OFF in a for a in plain["argv"])
    good = plain["ok"] and plain["native_spawns"] == 1 and plain["on_spawn_calls"] == 1 and clean
    results["uncapped"] = {"status": "ok" if good else "FAIL", "detail": {
        k: plain[k] for k in ("ok", "error", "native_spawns", "on_spawn_calls")} | {"no_gateway_argv": clean}}
    return results


def verify(explicit_root: str | None = None) -> dict:
    if not shutil.which("node"):
        raise VerifyError("node is required by the workflow runtime and is not on PATH")
    root, stamped = resolve_engine_root(explicit_root)
    workflow, headless = _import_engine(root)
    from coordinator_core import temp_layout

    base = temp_layout.scratch_root()
    base.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix="verify-codex-worker-gateway-", dir=base)).resolve()
    try:
        results = run_scenarios(Harness(workflow, headless, scratch))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    scenarios = {name: results[name]["status"] for name in EXPECTED}
    return {
        "engine_root": str(root), "stamped": stamped,
        "workflow_py": str(Path(workflow.__file__).resolve()),
        "workflow_sha256": fingerprint(root),
        **scenarios,
        "ok": all(scenarios[name] == expected for name, expected in EXPECTED.items()),
        "details": {name: results[name]["detail"] for name in EXPECTED},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="print the receipt as JSON")
    parser.add_argument("--engine-root", help="engine root to verify instead of the installed one")
    options = parser.parse_args(argv)
    try:
        receipt = verify(options.engine_root)
    except VerifyError as exc:
        print(f"verify-codex-worker-gateway: {exc}", file=sys.stderr)
        return 2
    if options.json:
        print(json.dumps(receipt, indent=2))
    else:
        print(f"engine_root: {receipt['engine_root']}\nworkflow.py sha256: {receipt['workflow_sha256']}")
        for name in EXPECTED:
            print(f"{name}: {receipt[name]}")
    return 0 if receipt["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
