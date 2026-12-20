"""Host-side headless UE automation leg: admit, spawn the example-game-repo entry, parse its report.

Runs in the workflow-fire host process beside the pytest leg, never inside the warm engine.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Optional, Union

from coordinator_core.ue_automation import headless_contract as contract

DECLARED_PEAK_MB = 8192.0
LEG_OUT_NAME = "test-leg-ue.json"
ADMISSION_NOTE = "headless ue automation leg"


def configured_entry() -> str:
    """The example-game-repo entry from settings-home key ``ue_automation.headless_entry``.

    Raises ``UeHeadlessEntryUnset`` naming the key when it is unset.
    """
    from coordinator_core.machine_resolver import registry_get

    return contract.resolve_entry_point({contract.HEADLESS_ENTRY_KEY: registry_get(contract.HEADLESS_ENTRY_KEY)})


def _infra_record(uproject: str, test_filter: str, summary: str, *, fixable: bool, **extra: object) -> dict:
    record = contract._infra()
    record.update(uproject=uproject, filter=test_filter, exit_code=None, summary=summary,
                  fixable=fixable, **extra)
    return record


def _post(phase: str, session_id: str, run: str, **kwargs: object) -> None:
    from coordinator_core.group_em import admission_post

    try:
        admission_post.post(phase, session_id, run=run, note=ADMISSION_NOTE, headless=True, **kwargs)
    except Exception:  # noqa: BLE001 -- an admission line never fails the leg
        pass


def _finish(record: dict, run_dir: Path, out_name: str) -> dict:
    out = run_dir / out_name
    tmp = out.with_name(f"{out.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(record, indent=2), encoding="utf-8")
    os.replace(tmp, out)
    return record


def run_headless_leg(
    run_dir: Union[str, Path],
    uproject: str,
    test_filter: str,
    timeout: float,
    *,
    session_id: str,
    run: str,
    cwd: Union[str, Path, None] = None,
    out_name: str = LEG_OUT_NAME,
    entry: Optional[str] = None,
) -> dict:
    """Run one headless filter through the example-game-repo entry and write ``<run_dir>/<out_name>``; return the leg record.

    Admission: ``request_and_wait(headless=True)`` then a START line; END is posted on every exit
    path. The entry runs without ``--render-reason`` (``-nullrhi``). Record ``status`` is ``pass``,
    ``fail`` or ``test_infra_failure`` (exit 2, no report, refused admission, unset entry key,
    timeout); an infra failure never reads as a product red. A report whose
    ``guard.refused`` is true carries ``fixable`` False.
    """
    from coordinator_core.group_em import slot_wait
    from coordinator_core.win_portability import no_console_creationflags

    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    try:
        entry = entry or configured_entry()
    except contract.UeHeadlessEntryUnset as exc:
        return _finish(_infra_record(uproject, test_filter, str(exc), fixable=False,
                                     refusal=contract.HEADLESS_ENTRY_KEY), run_dir, out_name)
    tag = hashlib.sha1(f"{uproject}::{test_filter}".encode("utf-8")).hexdigest()[:8]
    report_path = run_dir / f"ue-report-{tag}.json"
    log_base = run_dir / f"ue-headless-{tag}"
    report_path.unlink(missing_ok=True)
    argv = contract.build_headless_argv(entry, uproject, test_filter, report_path)
    admitted = slot_wait.request_and_wait(
        session_id, run, DECLARED_PEAK_MB, timeout_s=max(0.0, timeout), headless=True)
    if not admitted.get("admitted"):
        reason = admitted.get("reason", "unknown")
        return _finish(_infra_record(uproject, test_filter, f"slot admission refused: {reason}",
                                     fixable=False, admission=admitted), run_dir, out_name)
    pids: list[int] = []
    try:
        remaining = max(1.0, timeout - (time.monotonic() - started))
        with log_base.with_suffix(".stdout").open("wb") as out, log_base.with_suffix(".stderr").open("wb") as err:
            try:
                proc = subprocess.Popen(argv, cwd=str(cwd) if cwd else None, stdin=subprocess.DEVNULL,
                                        stdout=out, stderr=err, **no_console_creationflags())
            except OSError as exc:
                return _finish(_infra_record(uproject, test_filter,
                                             f"entry did not launch: {type(exc).__name__}: {exc}",
                                             fixable=False, argv=argv), run_dir, out_name)
            pids.append(proc.pid)
            _post("START", session_id, run, pids=pids, declared_peak_mb=DECLARED_PEAK_MB,
                  slot_id=admitted.get("slot_id"))
            try:
                exit_code = proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                return _finish(_infra_record(uproject, test_filter, f"entry timed out after {remaining:.0f}s",
                                             fixable=False, argv=argv), run_dir, out_name)
        record = contract.parse_report(report_path, exit_code)
        record.update(uproject=uproject, filter=test_filter, exit_code=exit_code, argv=argv,
                      report_path=str(report_path), stdout_path=str(log_base.with_suffix(".stdout")),
                      stderr_path=str(log_base.with_suffix(".stderr")))
        if record["status"] == contract.STATUS_INFRA:
            refused = bool(record["guard"]["refused"])
            record["fixable"] = not refused
            record["summary"] = (
                f"test_infra_failure: example-game-repo entry exit {exit_code} "
                + ("(guard refused: " + str(record["guard"]["reason"]) + ")" if refused
                   else "with no valid schema_version 1 report" if not record["log_path"]
                   else "(infra or launch failure)"))
        return _finish(record, run_dir, out_name)
    finally:
        _post("END", session_id, run, pids=pids)
