"""The guard that `ceremony-run` warm-serves, and keeps warm-serving.

A live ceremony start burned on `EntrypointNotWarmLoadableError` (run
2d4f25358a, relayed by peer lo-17: the workday_start ceremony refused at the
warm door) because `coordinator/bin/ceremony-run.py` exists but carried no
`warm_entrypoint_allowlist.json` row. This module fails closed on findings with
no baseline to absorb them, mirroring `test_handoff_housekeeping_warm_serves.py`
(the allowlist row notes cite this test as the proof, not the row).

Negative-spec: this module does NOT import, exec, or invoke
`coordinator/bin/ceremony-run.py`. Importing the module body to test it is the
exact hazard the inert condition exists to detect.
"""

from __future__ import annotations

from pathlib import Path

from coordinator_core.warm.serve_classifier import classify_entrypoint

NAME = "ceremony-run"

_ALLOWLIST_PATH = (
    Path(__file__).resolve().parents[2] / "ops" / "warm_entrypoint_allowlist.json"
)


def test_the_script_resolves_and_the_allowlist_names_it() -> None:
    verdict = classify_entrypoint(NAME)
    assert verdict.script_exists, f"{NAME}: no script at {verdict.script_relpath}"
    import json

    data = json.loads(_ALLOWLIST_PATH.read_text(encoding="utf-8"))
    names = next(v for k, v in data.items() if k != "$comment" and isinstance(v, list))
    assert NAME in names, f"{NAME}: warm-serving but missing from the allowlist (fail-closed door refuses it)"


def test_main_is_callable_with_one_argument() -> None:
    verdict = classify_entrypoint(NAME)
    assert verdict.has_main, f"{NAME}: no module-level `main` def"
    assert verdict.main_arity_ok, f"{NAME}: `main` is not callable as main(argv)"


def test_the_module_body_is_inert() -> None:
    verdict = classify_entrypoint(NAME)
    assert verdict.inert and not verdict.non_stdlib_import and not verdict.sys_path_mutation, (
        f"{NAME}: the warm door loads this module body into the shared server process; "
        f"findings: {verdict.findings}"
    )
