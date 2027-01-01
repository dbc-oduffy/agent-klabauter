"""hooks.session_start_codex_windowsapps_heal: SessionStart run of the Codex WindowsApps path heal.

Port of the coordinator plugin's `session-start-codex-windowsapps-heal.py`. Always silent; the heal
does nothing off Windows and rewrites only the Codex host configs it declares itself.
"""

from __future__ import annotations

import os

from coordinator_core._hook_envelope import no_advisory, payload_of
from coordinator_core.install.codex_windowsapps_heal import heal
from coordinator_core.ipc import register_op

#: Empty: the heal's writes are declared by its own WRITE_SURFACE.
GENERATES: list = []


@register_op("hooks.session_start_codex_windowsapps_heal")
def _handler(params: dict, repo_root=None) -> dict:
    payload = payload_of(params)
    try:
        env = payload.get("env")
        codex_home = env.get("CODEX_HOME") if isinstance(env, dict) else None
        if codex_home:
            heal(env={**os.environ, "CODEX_HOME": str(codex_home)})
        else:
            heal()
    except Exception:
        pass
    return no_advisory()
