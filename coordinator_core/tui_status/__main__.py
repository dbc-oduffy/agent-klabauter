"""`python -m coordinator_core.tui_status`: no argument runs the cross-family conformance check;
`{agy,grok}` renders one status line from a stdin JSON payload and always exits 0."""
from __future__ import annotations

import json
import sys

from coordinator_core.tui_status import agy, grok
from coordinator_core.tui_status.model import FAMILIES, StatusModel, conformance, render

RENDERERS = {"agy": agy.line, "grok": grok.line}


def conformance_main() -> int:
    """Print `<family>: <line>` per family, then `conformant N/6`; exits 0."""
    sys.stdout.reconfigure(encoding="utf-8")
    rows = conformance()
    for family, line, _ in rows:
        sys.stdout.write(f"{family}: {line}\n")
    sys.stdout.write(f"conformant {sum(ok for *_, ok in rows)}/{len(FAMILIES)}\n")
    return 0


def _claim_grok_seat(payload: object) -> None:
    """Run the home autoclaim for one Grok payload. A failure leaves the line to print."""
    if not isinstance(payload, dict):
        return
    try:
        from coordinator_core.hooks.group_em_home_autoclaim import compute_context

        compute_context(payload)
    except Exception:  # noqa: BLE001 - a claim failure must not blank the status line
        return


def main(argv: list[str]) -> int:
    if not argv:
        return conformance_main()
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    renderer = RENDERERS.get(argv[0])
    family = argv[0] if argv[0] in FAMILIES else "claude"
    try:
        payload = json.loads(sys.stdin.read())
    except (ValueError, OSError):
        payload = None
    if argv[0] == "grok":
        _claim_grok_seat(payload)
    try:
        text = renderer(payload) if renderer and isinstance(payload, dict) else render(StatusModel(), family=family)
    except (ValueError, OSError):
        text = render(StatusModel(), family=family)
    sys.stdout.write(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
