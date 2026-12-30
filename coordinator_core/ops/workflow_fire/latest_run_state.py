"""Read the latest admitted request's durable evidence without refreshing it."""
from __future__ import annotations

import json
import re
from pathlib import Path, PurePosixPath, PureWindowsPath

from coordinator_core.ops._path_guard import safe_id
from coordinator_core.tui_status.session_status import SessionStatusStore, current_pm_turn


def _object(path: Path) -> dict | None:
    try:
        with path.open("rb") as stream:
            raw = stream.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            return None
        row = json.loads(raw)
        return row if isinstance(row, dict) else None
    except (OSError, ValueError):
        return None


def _paths(value) -> list[str] | None:
    if not isinstance(value, list) or not value:
        return None
    if not all(isinstance(path, str) and path and "\x00" not in path and not PureWindowsPath(path).drive
               and not PurePosixPath(path.replace("\\", "/")).is_absolute()
               and PurePosixPath(path.replace("\\", "/")).parts
               and ".." not in PurePosixPath(path.replace("\\", "/")).parts for path in value):
        return None
    return sorted({path.replace("\\", "/") for path in value})


def _sha(value) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value) else None


def retain_landed_revision(record: dict) -> None:
    """At terminal publication, retain paths only when the measured commit has the landed tree and parent."""
    if record.get("state") != "exited" or not record.get("request_generation"):
        return
    landing = record.get("landing")
    run_id = record.get("run_id")
    if not isinstance(landing, dict) or landing.get("committed") is not True or not isinstance(run_id, str) or not safe_id(run_id):
        return
    sha = _sha(landing.get("sha"))
    if sha is None or (_paths(landing.get("landed_paths")) and _sha(landing.get("tree"))):
        return
    try:
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
        from coordinator_core.git.git_state import read_commit

        root = Path(record["repo_root"])
        measured = _object(record_dir(root, run_id) / "measured-rev.json")
        if not measured or not _sha(measured.get("tree")) or not _sha(measured.get("base_sha")):
            return
        commit = read_commit(root, sha)
        if commit is None or commit.tree != measured["tree"] or commit.parents != (measured["base_sha"],):
            return
        measured_paths = measured.get("paths"), measured.get("removed")
        if not all(isinstance(paths, list) for paths in measured_paths):
            return
        paths = _paths(measured_paths[0] + measured_paths[1])
        if paths is not None:
            record["landing"] = {"landed_paths": paths, **landing, "tree": commit.tree}
    except Exception:  # A missing revision proof cannot interfere with terminal publication.
        pass


def latest_run_state(repo_root: Path, session_id: str) -> dict:
    """Return conservative current-request evidence for the existing PreToolUse reader."""
    answer = {"clean_landed": False, "commit_sha": None, "run_id": None, "fire_id": None,
              "state": "absent", "exit_code": None, "outcome": None, "failure": None,
              "gap": None, "halt": None, "request_generation": None, "landed_paths": []}
    try:
        return _read_latest(Path(repo_root).resolve(), session_id, answer)
    except (OSError, ValueError, TypeError, AttributeError, KeyError, RuntimeError):
        return {**answer, "clean_landed": False, "state": "unknown"}


def _read_latest(root: Path, session_id: str, answer: dict) -> dict:
    store = SessionStatusStore()
    binding = store.request_binding(session_id, root)
    if binding is None:
        return answer
    answer.update(request_generation=binding["request_generation"], pm_turn=binding.get("pm_turn"), state="pending")
    pm_turn = current_pm_turn(root, session_id)
    if not pm_turn or pm_turn != binding.get("pm_turn"):
        answer.update(state="unknown" if not pm_turn else "superseded")
        return answer
    run_id, fire_id = binding.get("run_id"), binding.get("fire_id")
    if not isinstance(run_id, str) or not safe_id(run_id):
        return answer
    answer["run_id"] = run_id
    from coordinator_core.git.repo_root import git_common_dir
    from coordinator_core.session_hub_path import hub_for_common
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir, RECORD_DIR_ROOT, RUN_DIR_ROOT

    common = git_common_dir(str(root))
    if not common:
        return answer
    if not any(all((root / home / run_id / name).is_file() for name in ("run-stage.json", "run.json"))
               for home in (RECORD_DIR_ROOT, RUN_DIR_ROOT)):
        return answer
    directory = record_dir(root, run_id)
    stage_path, run_path = directory / "run-stage.json", directory / "run.json"
    stage, run = _object(stage_path), _object(run_path)
    if not stage or not run:
        answer["state"] = "unknown"
        return answer
    route = run.get("verified_em_route") or {}
    if (route.get("version") != 1 or route.get("session_id") != session_id or run.get("request_generation") != binding["request_generation"]
            or stage.get("submitter_session_id", stage.get("session_id")) != session_id):
        answer["state"] = "unknown"
        return answer
    if not isinstance(fire_id, str) or not safe_id(fire_id):
        if stage.get("stage") == "halted":
            answer.update(state="terminal", halt="halted", outcome="halted")
        return answer
    answer["fire_id"] = fire_id
    fire_path = hub_for_common(Path(common)) / "workflow-fires" / f"{fire_id}.json"
    fire = _object(fire_path)
    if not fire:
        if fire_path.exists():
            answer["state"] = "unknown"
        return answer
    if (fire.get("request_generation") != binding["request_generation"]
            or fire.get("run_id") != run_id or fire.get("fire_id") != fire_id
            or fire.get("caller_session_id") != session_id or Path(fire["repo_root"]).resolve() != root
            or fire.get("registration_generation") != binding["registration_generation"]
            or stage.get("registration_generation") != binding["registration_generation"]
            or stage.get("fire_id") != fire_id):
        answer["state"] = "unknown"
        return answer
    answer.update(exit_code=fire.get("exit_code"), outcome=fire.get("outcome"))
    if fire.get("state") != "exited":
        return answer
    answer["state"] = "terminal"
    landing = fire.get("landing") or {}
    result = fire.get("result") or {}
    sha = _sha(landing.get("sha")) if landing.get("committed") is True else None
    paths = _paths(landing.get("landed_paths"))
    measured_path = directory / "measured-rev.json"
    measured = _object(measured_path)
    tested_sha = sha
    if (sha and measured and _sha(measured.get("tree")) and measured.get("tree") == landing.get("tree")
            and _sha(measured.get("sha"))):
        tested_sha = measured["sha"]  # Equal Git trees prove identical tested content.
    if "landed_paths" not in landing and sha and measured and measured.get("sha") == sha:
        present, removed = measured.get("paths"), measured.get("removed")
        if isinstance(present, list) and isinstance(removed, list):
            paths = _paths(present + removed)
    answer.update(commit_sha=sha, landed_paths=paths or [])
    halt_path, outcome_path, test_path = directory / "halted.json", directory / "run-outcome.json", directory / "test-leg.json"
    halt, outcome, test = _object(halt_path), _object(outcome_path), _object(test_path)
    halt_present = halt_path.exists()
    if (halt and halt.get("status") == "superseded") or run.get("continued_by"):
        answer["state"] = "superseded"
    elif stage.get("stage") == "halted" or (halt_present and (not halt or halt.get("status") not in ("landed", "closed"))):
        answer["halt"] = (halt or {}).get("halted") or "halted"
    answer["halt"] = answer["halt"] or result.get("halted") or result.get("halted_by") or fire.get("halt_reason") or fire.get("segment_halts")
    answer["failure"] = fire.get("error") or fire.get("failure_subtype") or landing.get("error") or landing.get("refused") or result.get("error") or result.get("refused")
    if answer["outcome"] in ("failed", "denied", "truncated") or (type(answer["exit_code"]) is int and answer["exit_code"] != 0):
        answer["failure"] = answer["failure"] or answer["outcome"] or "nonzero exit"
    criterion = ((outcome or {}).get("inline_review") or {}).get("criterion") or {}
    verification = landing.get("post_land_scoped_tests") or {}
    passed = (sha is not None and verification.get("sha") == sha and verification.get("status") == "passed")
    if not passed and not verification and test and sha:
        passed = (test.get("measured_rev") == tested_sha and (test.get("own_tree") or {}).get("at") == tested_sha
                  and test.get("status") == "pass" and type(test.get("tests_run")) is int and test["tests_run"] > 0
                  and test.get("tests_failed") == 0 and not any(test.get(key) for key in
                      ("skipped", "failing", "pre_existing", "missing_targets", "test_infra_failure")))
    validation = result.get("validation") or {}
    unchecked = validation.get("not_checked")
    if (not passed or criterion.get("status") != "met" or landing.get("criterion_status") not in (None, "met")
            or result.get("criterion_status") not in (None, "met")
            or any(result.get(key) for key in ("incomplete", "blocked", "withheld", "owed"))
            or (unchecked and unchecked != ["nothing recorded as not checked"])
            or any(landing.get(key) for key in ("withheld", "rows_unlanded", "owed_post_landing", "post_commit_owed",
                                               "completion_gate", "product_residue", "ledger_partial", "sync_incomplete"))
            or landing.get("ok") is False or landing.get("closed_as") == "partial"
            or (outcome or {}).get("incomplete_chunks")):
        answer["gap"] = "verification or completion evidence missing or incomplete"
    snapshots = ((stage_path, stage), (run_path, run), (fire_path, fire), (halt_path, halt),
                 (outcome_path, outcome), (measured_path, measured), (test_path, test))
    if (any(_object(path) != original for path, original in snapshots)
            or halt_path.exists() != halt_present
            or store.request_binding(session_id, root) != binding or current_pm_turn(root, session_id) != pm_turn):
        return {**answer, "state": "unknown", "commit_sha": None, "landed_paths": []}
    answer["clean_landed"] = bool(
        answer["state"] == "terminal" and stage.get("stage") == "landed" and answer["outcome"] == "clean"
        and type(answer["exit_code"]) is int and answer["exit_code"] == 0 and sha and paths
        and not (answer["halt"] or answer["gap"] or answer["failure"])
    )
    return answer
