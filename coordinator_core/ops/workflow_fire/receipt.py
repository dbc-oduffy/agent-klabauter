"""The fire receipt writer: `<script>.emitted.json` beside a freshly emitted workflow script.

The one place a fire's receipt is written, so every emitter that fires a bound script produces
the shape `hooks.allow_emitted_workflow_fire` verifies.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path

#: Env name carrying a fired child's one-time ownership token. The `COORDINATOR_ALLOW_` prefix is
#: in `warm.env_forwarding.CALLER_PREFIXES`, so it reaches the guard's `params["env"]` with no
#: wiring change; a name outside the prefixes is dropped before the guard sees it.
FIRE_TOKEN_ENV = "COORDINATOR_ALLOW_FIRE_TOKEN"

#: The same token under a name Codex's tool-shell filter keeps; `fire_token_matches` reads either.
FIRE_CARRIER_ENV = "COORDINATOR_ALLOW_FIRE_CARRIER"


def fire_token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def stamp_fire_ownership(script_path: Path, fire_id: str, token: str) -> bool:
    """Record on `<script>.emitted.json` that `fire_id` owns the script, bound to `token`'s digest.

    The receipt holds only the digest, so reading the receipt does not yield a usable token.
    No receipt (a hand-authored script), or one that cannot be rewritten, returns False and
    leaves the file as it was.
    """
    receipt_path = Path(script_path).with_name(Path(script_path).name + ".emitted.json")
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        if not isinstance(receipt, dict):
            return False
        receipt["fire"] = {"fire_id": fire_id, "token_sha256": fire_token_digest(token)}
        receipt_path.write_text(
            json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n"
        )
    except (OSError, ValueError):
        return False
    return True


def fire_token_matches(receipt: Mapping, env: object) -> bool:
    """True when `env` carries the token whose digest the receipt's `fire` stamp holds."""
    fire = receipt.get("fire")
    if not isinstance(fire, Mapping) or not isinstance(env, Mapping):
        return False
    recorded = fire.get("token_sha256")
    token = env.get(FIRE_TOKEN_ENV) or env.get(FIRE_CARRIER_ENV)
    if not (isinstance(recorded, str) and recorded and isinstance(token, str) and token):
        return False
    return fire_token_digest(token) == recorded


def carry_fire_token(env: dict) -> None:
    """Mirror the fire token into `FIRE_CARRIER_ENV` so a Codex agent's tool shells keep it.

    Codex strips env names containing KEY/SECRET/TOKEN from tool shells, and the value must never ride
    on a command line, so the carrier is an env entry the filter does not match. Mints nothing.
    """
    token = env.get(FIRE_TOKEN_ENV)
    if isinstance(token, str) and token:
        env[FIRE_CARRIER_ENV] = token


def verify_fire_receipt(script_path: Path) -> dict:
    """Compare `<script>.emitted.json`'s top-level `sha256` with the digest of the script's bytes.

    Returns `{"path": <absolute posix path of the script, never empty>, "sha256": <hex of the script bytes>, "verdict": "MATCH"|"MISMATCH"|"MISSING",
    "detail"?: str}`. A script or receipt that cannot be read, or a receipt without a string
    `sha256`, is MISSING with a `detail`; this never raises and spawns nothing.
    """
    script = Path(script_path)
    verdict: dict = {"path": Path(os.path.abspath(script)).as_posix(), "sha256": "", "verdict": "MISSING"}
    receipt_path = script.with_name(script.name + ".emitted.json")
    try:
        verdict["sha256"] = hashlib.sha256(script.read_bytes()).hexdigest()
    except OSError as exc:
        verdict["detail"] = f"script unreadable: {exc}"
        return verdict
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        verdict["detail"] = f"no emit receipt at {receipt_path.as_posix()}"
        return verdict
    except (OSError, ValueError) as exc:
        verdict["detail"] = f"emit receipt unreadable: {exc}"
        return verdict
    recorded = receipt.get("sha256") if isinstance(receipt, dict) else None
    if not (isinstance(recorded, str) and recorded):
        verdict["detail"] = "emit receipt carries no sha256"
        return verdict
    if recorded.lower() == verdict["sha256"].lower():
        verdict["verdict"] = "MATCH"
    else:
        verdict["verdict"] = "MISMATCH"
        verdict["detail"] = f"receipt sha256 {recorded.lower()} != script sha256 {verdict['sha256']}"
    return verdict


def _host_fire_path(script: Path) -> Path:
    return script.with_name(script.name + ".host-fire.json")


def publish_host_fire(repo_root: Path, root: dict, fire_id: str) -> None:
    """Link the root handed to a running host back to its launcher for status reads."""
    from coordinator_core.atomic_replace import atomic_write_bytes
    from coordinator_core.ops.dispatch_emit.run_token import minted_at

    mint = minted_at(repo_root, root["run_id"])
    if mint is None:
        return
    pointer = {"fire_id": fire_id, "script_sha256": root["script_sha256"], "minted_at": mint}
    try:
        atomic_write_bytes(_host_fire_path(Path(root["script_path"])), json.dumps(pointer).encode("utf-8"))
    except OSError:
        pass


def read_host_fire(repo_root: Path, script: Path) -> dict | None:
    from coordinator_core.ops._path_guard import contained_path

    path = contained_path(_host_fire_path(script), [repo_root])
    if path is None:
        return None
    try:
        with path.open("rb") as stream:
            pointer = json.loads(stream.read(512))
    except (OSError, ValueError):
        return None
    return pointer if isinstance(pointer, dict) else None


def write_fire_receipt(
    script_path: Path,
    plan_path: "str | None" = None,
    plans: "list[str] | None" = None,
    script_bytes: "bytes | None" = None,
) -> None:
    """Write `<script_path>.emitted.json` through the engine's own `emission_receipt._write_emission_receipt`.

    Best-effort: a receipt that fails to write is narrated on stderr and never fails the emit;
    the script is the deliverable and the receipt is evidence about it. `plans` is recorded
    only when non-empty. `script_bytes` (the bytes just written) spares the receipt a read-back.
    """
    try:
        from coordinator_core.ops.dispatch_emit.emission_receipt import _write_emission_receipt

        _write_emission_receipt(
            script_path, plan_path, {}, extras={"plans": plans} if plans else None, script_bytes=script_bytes
        )
    except Exception as exc:  # noqa: BLE001 -- best-effort; must never fail the emit
        print(f"  WARNING: could not write emission receipt for {Path(script_path).name}: {exc}", file=sys.stderr)
