"""grok.wake op: wake an idle Grok session whose mail is queued, via the Unimatrix grok adapter."""
import sys
from pathlib import Path

from coordinator_core.ipc import register_op

PARAMS_SCHEMA = {
    "type": "object", "properties": {
        "session_id": {"type": "string", "minLength": 1, "description": "Grok session id whose queued inbox mail needs a turn."},
        "home": {"type": "string", "description": "Grok state dir; defaults to the grok adapter's own resolution."},
    }, "required": ["session_id"], "additionalProperties": False,
}

_PLUGIN_BIN = Path(__file__).resolve().parents[2] / "coordinator" / "bin"


def wake_session(session_id: str, home=None, **seams) -> dict:
    """Call adapters.grok.wake(home, session_id, **seams); the adapter import is lazy (this module is eager-loaded).

    Returns the adapter's {"woke": ...} dict; never raises.
    """
    try:
        if str(_PLUGIN_BIN) not in sys.path:
            sys.path.insert(0, str(_PLUGIN_BIN))
        from _unimatrix.adapters import grok

        return grok.wake(Path(home) if home else grok.grok_home(), session_id, **seams)
    except Exception as exc:  # noqa: BLE001 -- the op contract is a woke:false reason, never a raise
        return {"woke": False, "reason": f"grok.wake unavailable: {type(exc).__name__}: {exc}"}


@register_op("grok.wake", params_schema=PARAMS_SCHEMA)
def wake(params, repo_root=None) -> dict:
    """Wake the idle Grok session `session_id`: {"woke": True, "pid": n} or {"woke": False, "reason": str[, "live": True]}."""
    return wake_session(params["session_id"], params.get("home"))
