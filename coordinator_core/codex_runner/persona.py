"""Registered codex_runner persona mode: shared role definition, configured provider."""
from pathlib import Path

from coordinator_core.codex_runner.contract import RunResult, STATUS_FAILED, STATUS_OK
from coordinator_core.worker_contracts import persona_prompt, resolve
from coordinator_core.worker_contracts.worker import supervise
from coordinator_core.codex_runner.output import brief_with_invite, read_output, reply_for_em, resolve_sidecar


def run(req, run_dir, on_spawn) -> RunResult:
    run_dir = Path(run_dir)
    sidecar = resolve_sidecar(run_dir, req.assignment)
    resolved = resolve(Path(req.tier_map), req.provider, "opus")
    task = brief_with_invite(Path(req.task_file).read_text(encoding="utf-8"), sidecar)
    prompt = persona_prompt(Path(req.persona), task, "opus")
    output_path = run_dir / "persona.stdout"
    with output_path.open("w", encoding="utf-8") as output:
        code = supervise(Path(req.repo_root), prompt, req.assignment, list(resolved.argv),
                          provider=req.provider, mode="persona", stdout=output, on_spawn=on_spawn)
    text, output_usage = read_output(output_path)
    text = reply_for_em(text, run_dir, sidecar)
    return RunResult(run_id=run_dir.name, status=STATUS_OK if code == 0 else STATUS_FAILED,
                     output=text, usage=output_usage,
                     error=None if code == 0 else f"provider exited {code}")
