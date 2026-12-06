#!/usr/bin/env python3
"""Measure the four publish end-of-run gates on a real row with a synthetic small changed set.

Drives `dispatch_end_of_run_{private_name,live_identifier,identity_check}_gate` through their real
scope interface (`row_scopes=` / `union_scopes=`, built as the round loop builds them) and
`dispatch_end_of_run_unimatrix_inbound_gate`, and prints one line per gate:
`gate=<name> mode=paths|full files_scanned=N process_ms=X ok=B scoped_kwarg=B` (inbound: `wall_ms=X`).
`mode` and `files_scanned` are read from the gate's own `[gate] ... mode=... files=N` stdout line.
CPU gates are timed with process CPU time; inbound reports wall time. A gate with no stamp scans in
full and seeds its stamp on a clean pass, so run twice: `run=seed` first, `run=scoped` after.
A false `ok` prints `cause=` with the gate's own stderr.
"""
from __future__ import annotations

import argparse
import contextlib
import importlib.util
import inspect
import io
import re
import sys
import tempfile
import time
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_GATE_LINE = re.compile(r"\[gate\] (?P<label>.+?): mode=(?P<mode>paths|full)(?: files=(?P<files>\d+))?")


def _load_publish() -> "object":
    """`coordinator/bin/publish.py` loaded by file path (it is a script, not a package)."""
    spec = importlib.util.spec_from_file_location("_bench_publish", _REPO_ROOT / "coordinator" / "bin" / "publish.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _resolve_row(pub, row: str, percolate_root: "str | None") -> "tuple[object, dict, object, dict, Path]":
    """`(target, section, engine_agent_klabauter, store, percolate_root)` for `row`, resolved as `main` resolves them."""
    pub._bootstrap_engine()
    root, _rung = pub._resolve_percolate_root_and_rung(override=percolate_root)
    setup_dir = root / "setup"
    rows = pub._load_rows(setup_dir, target_filter=row, portable_targets_file=pub._committed_portable_targets_file(setup_dir))
    matching = [r for r in rows if r.split("|", 1)[0] == row]
    if not matching:
        raise SystemExit(f"bench-publish-gates: no resolved row named {row!r}")
    target = pub.parse_target_row(matching[0])
    agent_klabauter_pct = pub._import_agent_klabauter_percolate()
    store = pub.assert_percolate_store_ready(agent_klabauter_pct, pub.locate_percolate_store(setup_dir))
    return target, agent_klabauter_pct.resolve_target(store, row), agent_klabauter_pct, store, root


def _pick_changed(payload: "list[tuple[str, Path]]", n: int) -> "list[str]":
    """`n` payload rels spread evenly over the sorted payload (deterministic, mixed file kinds)."""
    if n <= 0 or not payload:
        return []
    step = max(1, len(payload) // n)
    return [payload[i][0] for i in range(0, len(payload), step)][:n]


def _captured(fn, *a, **kw) -> "tuple[object, float, str, str]":
    """`(result, process_ms, stdout, stderr)` of `fn(*a, **kw)`; a raise is a False result with its text on stderr."""
    out, err = io.StringIO(), io.StringIO()
    started = time.process_time()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            result = fn(*a, **kw)
        except Exception as exc:  # noqa: BLE001 - the bench reports a raising gate as a failed one
            print(f"bench: gate raised {type(exc).__name__}: {exc}", file=err)
            result = False
    return result, (time.process_time() - started) * 1000.0, out.getvalue(), err.getvalue()


def _gate_lines(stdout: str) -> "list[tuple[str, str, int | None]]":
    """`(label, mode, files)` for each `[gate]` line the gate itself printed."""
    found = []
    for m in _GATE_LINE.finditer(stdout):
        found.append((m.group("label"), m.group("mode"), int(m.group("files")) if m.group("files") else None))
    return found


def _cause(stderr: str) -> str:
    """The first lines of the gate's stderr (the hit or error that failed it), one line."""
    lines = [ln.strip() for ln in stderr.splitlines() if ln.strip()]
    return " | ".join(lines[:4])[:600] if lines else "none-printed"


def _report(gate: str, lines: "list[tuple[str, str, int | None]]", leg: str, ms: float, ok: object,
            scoped: bool, stderr: str, union_files: "int | None" = None) -> str:
    """One report line; `leg` picks the `[gate]` line carrying the row's mode (`private-name`, `live-identifier`)."""
    row_leg = [ln for ln in lines if ln[0].endswith(f" {leg}")]
    mode = row_leg[-1][1] if row_leg else "unknown"
    files = row_leg[-1][2] if row_leg and row_leg[-1][2] is not None else 0
    text = f"gate={gate} mode={mode} files_scanned={files} process_ms={ms:.0f} ok={ok} scoped_kwarg={scoped}"
    union = [ln for ln in lines if ln[0].endswith("private-name assembled")]
    if union:
        text += f" union_mode={union[-1][1]} union_files={union_files}"
    if not ok:
        text += f" cause={_cause(stderr)}"
    return text


def main(argv: "list[str] | None" = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--row", default="agent-klabauter", help="publish row name (default: agent-klabauter)")
    ap.add_argument("--changed", type=int, default=5, help="size of the synthetic changed set (default: 5)")
    ap.add_argument("--no-inbound", action="store_true", help="skip the inbound gate (it waits on the network)")
    ap.add_argument("--percolate-root", default=None, help="override the resolved percolate root")
    args = ap.parse_args(argv)

    import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
    import cc_invoke

    cc_invoke.ensure_engine_on_path(__file__)
    pub = _load_publish()
    target, section, agent_klabauter_pct, store, percolate_root = _resolve_row(pub, args.row, args.percolate_root)
    ctx = pub.PercolateEngineContext(engine_agent_klabauter=agent_klabauter_pct, store=store,
                                     accepts_written_paths=pub._engine_accepts_written_paths(agent_klabauter_pct))  # noqa: SLF001
    rkl = pub._load_repo_key_literals()  # noqa: SLF001

    payload = pub._row_payload_files(target, rkl)  # noqa: SLF001
    changed = _pick_changed(payload, args.changed)
    payload_size = len(payload)
    sections = [(target, section)]
    pn_stamp = pub._gate_stamp_path(target, f"private-name-{target.name}")  # noqa: SLF001
    lv_stamp = pub._gate_stamp_path(target, f"live-identifier-{target.name}")  # noqa: SLF001
    seeded = bool(pn_stamp and pn_stamp.is_file() and lv_stamp and lv_stamp.is_file())
    dest_dir = getattr(target, "dest_dir", None)
    repo_root = pub._dest_repo_root(Path(dest_dir)) if dest_dir is not None else None  # noqa: SLF001
    union_seeded = repo_root is not None and pub._gate_scope(  # noqa: SLF001
        types_ns(repo_root), set(), "private-name-union", pub._gate_rule_version(pub._load_private_name_scan())) is not None  # noqa: SLF001

    out_lines: "list[str]" = []
    scratch = Path(tempfile.mkdtemp(prefix="bench-publish-gates-"))
    try:
        union = scratch / "union"
        from coordinator_core.percolate import engine as pct
        params = pct._resolve_transform_params(section)  # noqa: SLF001
        for rel in changed:
            dst = union / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            data = (target.source_dir / rel).read_bytes()
            if b"\0" not in data:
                # trap: raw source holds the private name the transform scrubs; a raw union fails the gate falsely
                data = pct._apply_content_transforms(  # noqa: SLF001
                    data.decode("utf-8", errors="replace"), params, rel).encode("utf-8")
            dst.write_bytes(data)
        row_scopes = {target.name: (set(changed), None)}
        union_scopes = {union: (repo_root, [union / rel for rel in changed], not union_seeded)} if repo_root is not None else {}

        pn_params = inspect.signature(pub.dispatch_end_of_run_private_name_gate).parameters
        lv_params = inspect.signature(pub.dispatch_end_of_run_live_identifier_gate).parameters
        pn_scoped = "row_scopes" in pn_params and bool(row_scopes)
        lv_scoped = "row_scopes" in lv_params and bool(row_scopes)
        pn_kw: dict = {"percolate_root": percolate_root}
        if pn_scoped:
            pn_kw["row_scopes"] = row_scopes
        if "union_scopes" in pn_params and union_scopes:
            pn_kw["union_scopes"] = union_scopes
        lv_kw: dict = {"row_scopes": row_scopes} if lv_scoped else {}

        pn_ok, pn_ms, pn_out, pn_err = _captured(
            pub.dispatch_end_of_run_private_name_gate, ctx, sections, [("bench-union", union)], **pn_kw)
        out_lines.append(_report("private-name", _gate_lines(pn_out), "private-name", pn_ms, pn_ok,
                                 pn_scoped and "union_scopes" in pn_kw, pn_err, union_files=len(changed)))
        lv_ok, lv_ms, lv_out, lv_err = _captured(
            pub.dispatch_end_of_run_live_identifier_gate, ctx, sections, **lv_kw)
        out_lines.append(_report("live-identifier", _gate_lines(lv_out), "live-identifier", lv_ms, lv_ok,
                                 lv_scoped, lv_err))

        if repo_root is None:
            out_lines.append("gate=identity mode=skipped files_scanned=0 process_ms=0 note=no-destination-repo")
        else:
            prefix = pub._dest_prefix_for(Path(dest_dir))  # noqa: SLF001
            abs_changed = {repo_root / (f"{prefix}/{r}" if prefix else r) for r in changed}
            seen: "dict[str, object]" = {}
            real_paths = getattr(agent_klabauter_pct, "run_identity_check_paths", None)
            real_full = agent_klabauter_pct.run_identity_check

            def spy_full(*a, **kw) -> "dict":
                res = real_full(*a, **kw)
                seen["res"] = res
                return res

            def spy_paths(*a, **kw) -> "dict":
                res = real_paths(*a, **kw)
                seen["res"] = res
                return res

            agent_klabauter_pct.run_identity_check = spy_full
            if real_paths is not None:
                agent_klabauter_pct.run_identity_check_paths = spy_paths
            try:
                id_ok, id_ms, _o, id_err = _captured(
                    pub.dispatch_end_of_run_identity_check, ctx, [repo_root], target_filtered=True,
                    changed_files_by_repo_root={repo_root: abs_changed})
            finally:
                agent_klabauter_pct.run_identity_check = real_full
                if real_paths is not None:
                    agent_klabauter_pct.run_identity_check_paths = real_paths
            res = seen.get("res") or {}
            mode = "full" if not isinstance(res, dict) or res.get("mode", "full") == "full" else "paths"
            scanned = res.get("scanned") if isinstance(res, dict) else None
            skipped = bool(res.get("skipped")) if isinstance(res, dict) else True
            text = (f"gate=identity mode={'skipped' if skipped else mode} files_scanned={scanned} "
                    f"process_ms={id_ms:.0f} ok={id_ok} scoped_kwarg={bool(abs_changed)}")
            out_lines.append(text + (f" cause={_cause(id_err)}" if not id_ok else ""))

        if not args.no_inbound:
            started = time.monotonic()
            ib_ok, _ms, _o, ib_err = _captured(pub.dispatch_end_of_run_unimatrix_inbound_gate, out=io.StringIO())
            text = f"gate=unimatrix-inbound mode=n/a wall_ms={(time.monotonic() - started) * 1000.0:.0f} ok={ib_ok}"
            out_lines.append(text + (f" cause={_cause(ib_err)}" if not ib_ok else ""))
    finally:
        import shutil

        shutil.rmtree(scratch, ignore_errors=True)

    run = "seed" if any(" mode=full" in ln for ln in out_lines if ln.startswith(("gate=private-name", "gate=live-identifier"))) else "scoped"
    print(f"row={args.row} payload_files={payload_size} changed={len(changed)} run={run} stamps_before={seeded} "
          f"union_cold={not union_seeded}")
    for line in out_lines:
        print(line)
    return 0


def types_ns(repo_root: "Path | None") -> "object":
    """The `dest_dir`-only stand-in the union leg stamps against."""
    import types

    return types.SimpleNamespace(dest_dir=repo_root)


if __name__ == "__main__":
    raise SystemExit(main())
