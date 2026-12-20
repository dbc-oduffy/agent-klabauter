"""JSON-RPC "verify.ue_headless_test_leg": the compute-only probe of the headless UE automation leg.

``{"probe": true}`` reports whether settings-home key ``ue_automation.headless_entry`` resolves
and the argv the host leg would run. The op never launches the editor: the run itself happens
host-side in ``coordinator_core.ue_automation.headless_leg``, reached by ``verify.host_test_leg``
given a ``ue:<uproject>::<filter>`` target.

Registered in ``coordinator_core/ops/__init__.py``, ``_registry_map.py``, ``op_scopes.py`` (scope
"none") and ``authz/classification.py`` (COMPUTE_ONLY).

Negative-spec:
    - Never spawns, never writes, never raises: an invalid param is ``{"error": ...}``.
    - A missing entry key is a typed refusal naming ``ue_automation.headless_entry``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from coordinator_core.ipc import register_op


@register_op("verify.ue_headless_test_leg")
def _verify_ue_headless_test_leg(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "verify.ue_headless_test_leg" handler.

    Params:
        probe (bool) -- must be true; the editor run is host-side only.
        uproject (str, optional) -- uproject named in the returned argv; default a placeholder.
        filter (str, optional) -- test filter named in the returned argv; default a placeholder.

    Returns:
        {"entry_resolved": True, "entry", "argv"} when the key resolves;
        {"entry_resolved": False, "refusal": "ue_automation.headless_entry", "error"} when unset;
        {"error": str} on an invalid param.
    """
    from coordinator_core.ue_automation import headless_contract, headless_leg

    p = params if isinstance(params, dict) else {}
    if p.get("probe") is not True:
        return {"error": "probe must be true: the headless leg runs host-side through verify.host_test_leg"}
    uproject, test_filter = p.get("uproject", "<uproject>"), p.get("filter", "<filter>")
    if not isinstance(uproject, str) or not uproject or not isinstance(test_filter, str) or not test_filter:
        return {"error": "uproject and filter must be non-empty str when given"}
    try:
        entry = headless_leg.configured_entry()
    except headless_contract.UeHeadlessEntryUnset as exc:
        return {"entry_resolved": False, "refusal": headless_contract.HEADLESS_ENTRY_KEY, "error": str(exc)}
    argv = headless_contract.build_headless_argv(entry, uproject, test_filter, "<report>")
    return {"entry_resolved": True, "entry": entry, "argv": argv}
