"""Assemble a sizing in-process from an ask scout's returned fields."""
import json
from pathlib import Path, PurePosixPath, PureWindowsPath

from coordinator_core import sizing_assemble
from coordinator_core.ceremony_common.cli_dispatch import invoke_cli_main
from coordinator_core.ipc import CallerFacingValidationError, register_op
from coordinator_core.ops._research_contract import APPETITES
from coordinator_core.ops.dispatch_emit.ask_contract import scout_assemble_argv
from coordinator_core.ops.research_shape import _DEFAULT_APPETITE
from coordinator_core.session import record_homes

SIZINGS_PARTS = tuple(record_homes.home_rel("sizings").split("/"))


def _text_param(params: dict, key: str, *, required: bool) -> str:
    value = params.get(key)
    if value is None or value == "":
        if required:
            raise CallerFacingValidationError(f"sizing.assemble_scouted requires {key}")
        return ""
    if not isinstance(value, str):
        raise CallerFacingValidationError(f"sizing.assemble_scouted {key} must be a string")
    return value


def _checked_write(write: str) -> str:
    """The `write` path normalised to forward slashes, refused unless repo-relative under state/sizings/."""
    posix = write.replace("\\", "/")
    if PurePosixPath(posix).is_absolute() or PureWindowsPath(write).is_absolute() or PureWindowsPath(write).drive:
        raise CallerFacingValidationError("sizing.assemble_scouted write must be repo-relative")
    parts = PurePosixPath(posix).parts
    if ".." in parts:
        raise CallerFacingValidationError("sizing.assemble_scouted write must not contain '..'")
    if parts[: len(SIZINGS_PARTS)] != SIZINGS_PARTS or len(parts) <= len(SIZINGS_PARTS):
        raise CallerFacingValidationError("sizing.assemble_scouted write must be under state/sizings/")
    return "/".join(parts)


@register_op("sizing.assemble_scouted")
def _handler(params: dict, repo_root: Path | None = None) -> dict:
    """JSON-RPC "sizing.assemble_scouted": run sizing-assemble in-process from a scout's fields.

    Params: `fields` (object, the scout reply), `write` (repo-relative path under state/sizings/),
    `run_id`, optional `deliverable_id` and `relayed_ask_file`.

    Returns `{exit_code, stdout, stderr, sizing_present, decision}`: `exit_code` is the code
    `sizing_assemble.main` returned, `decision` the parsed `--json` stdout or null. Stderr includes
    an advisory when an invalid scout research appetite is replaced with the research default.
    """
    if repo_root is None:
        raise CallerFacingValidationError("sizing.assemble_scouted requires a repository")
    root = Path(repo_root)
    fields = params.get("fields")
    if not isinstance(fields, dict):
        raise CallerFacingValidationError("sizing.assemble_scouted requires fields (an object)")
    write = _checked_write(_text_param(params, "write", required=True))
    run_id = _text_param(params, "run_id", required=True)
    deliverable_id = _text_param(params, "deliverable_id", required=False)
    relayed = _text_param(params, "relayed_ask_file", required=False)
    if relayed and not Path(relayed).is_absolute():
        relayed = str(root / relayed)
    target = root / write
    research = fields.get("research")
    appetite = research.get("appetite") if isinstance(research, dict) else None
    advisory = ""
    if appetite is not None and appetite not in APPETITES:
        fields = {**fields, "research": {**research, "appetite": _DEFAULT_APPETITE}}
        advisory = f"Advisory: scout research appetite {appetite!r} is invalid. Using {_DEFAULT_APPETITE}."
    argv = scout_assemble_argv(
        fields,
        write_path=str(target),
        run_id=run_id,
        deliverable_id=deliverable_id,
        relayed_ask_file=relayed,
    )
    exit_code, stdout, stderr, _ = invoke_cli_main(sizing_assemble, argv)
    if advisory:
        stderr = f"{stderr.rstrip()}\n{advisory}\n" if stderr else f"{advisory}\n"
    try:
        decision = json.loads(stdout)
    except ValueError:
        decision = None
    return {
        "exit_code": exit_code,
        "stdout": stdout,
        "stderr": stderr,
        "sizing_present": exit_code == 0 and target.is_file(),
        "decision": decision,
    }
