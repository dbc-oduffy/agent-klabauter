#!/usr/bin/env python3
"""Measure the publish end-of-run repo-key/codename gate cost on a real row.

Loads the row as `publish.dispatch_end_of_run_repo_key_literal_gate` does, runs
`drifted_in_tree` + `codename_hits_in_tree` over its payload, and prints one line:
`files=N transformed=T memo_hits=M prefiltered=P process_ms=X`. `--cold-identity` serves
the gates no verdict cache (a transform-code change voids every verdict); the sweep memo
stays keyed by the real transform identity. Timing is process CPU time, never wall clock.
"""
from __future__ import annotations

import argparse
import importlib.util
import inspect
import json
import sys
import time
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_publish() -> "object":
    """`coordinator/bin/publish.py` loaded by file path (it is a script, not a package)."""
    spec = importlib.util.spec_from_file_location("_bench_publish", _REPO_ROOT / "coordinator" / "bin" / "publish.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _resolve_row(pub, row: str, percolate_root: "str | None") -> "tuple[object, dict]":
    """`(target, section)` for `row`, resolved from the same store and rows `main` uses."""
    pub._bootstrap_engine()
    root, _rung = pub._resolve_percolate_root_and_rung(override=percolate_root)
    setup_dir = root / "setup"
    rows = pub._load_rows(setup_dir, target_filter=row, portable_targets_file=pub._committed_portable_targets_file(setup_dir))
    matching = [r for r in rows if r.split("|", 1)[0] == row]
    if not matching:
        raise SystemExit(f"bench-repo-key-gate: no resolved row named {row!r}")
    target = pub.parse_target_row(matching[0])
    agent_klabauter_pct = pub._import_agent_klabauter_percolate()
    store = pub.assert_percolate_store_ready(agent_klabauter_pct, pub.locate_percolate_store(setup_dir))
    return target, agent_klabauter_pct.resolve_target(store, row)


def main(argv: "list[str] | None" = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--row", default="agent-klabauter", help="publish row name (default: agent-klabauter)")
    ap.add_argument("--cold-identity", action="store_true",
                    help="give the gates no verdict cache, as after a transform-code change")
    ap.add_argument("--base", action="store_true",
                    help="measure the pre-change gate: plain transform, no memo read, no codename prefilter "
                         "(memo_hits then counts inputs the sweep memo already held)")
    ap.add_argument("--percolate-root", default=None, help="override the resolved percolate root")
    args = ap.parse_args(argv)

    import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
    import cc_invoke

    cc_invoke.ensure_engine_on_path(__file__)
    pub = _load_publish()
    rkl = pub._load_repo_key_literals()
    from coordinator_core.percolate import engine as pct

    target, section = _resolve_row(pub, args.row, args.percolate_root)
    params = pct._resolve_transform_params(section)  # noqa: SLF001
    cache, digest, files = pub._repo_key_gate_cache(target, rkl, pct, params)  # noqa: SLF001
    if args.cold_identity:
        cache, digest = None, "bench-cold-identity"
    dest_dir = getattr(target, "dest_dir", None)
    dest_prefix = pub._dest_prefix_for(Path(dest_dir)) if dest_dir is not None else ""  # noqa: SLF001
    published_rel = getattr(pub, "_gate_published_rel", lambda *_: None)(section, params)
    codename_kwargs: dict = {}
    codename_stats: dict = {}
    if not args.base and hasattr(pct, "memoized_transform"):
        transform, stats = pct.memoized_transform(params, dest_prefix=dest_prefix, published_rel=published_rel)
        snap = lambda: (stats.transformed, stats.memo_hits)  # noqa: E731
    else:
        memo = pct._TransformMemo.load(pct._transform_memo_dir(), pct._transform_identity(params))  # noqa: SLF001
        counts = {"transformed": 0, "memo_hits": 0}

        def transform(text: str, rel: str) -> str:
            primary = f"{dest_prefix}/{rel}" if dest_prefix else rel
            counts["transformed"] += 1
            if memo.lookup(primary, text) is not None:
                counts["memo_hits"] += 1
            return pct._apply_content_transforms(text, params, primary)  # noqa: SLF001

        snap = lambda: (counts["transformed"], counts["memo_hits"])  # noqa: E731
    params_of_codename = inspect.signature(rkl.codename_hits_in_tree).parameters
    if not args.base and "splice_needles" in params_of_codename and callable(getattr(rkl, "codename_splice_needles", None)):
        codename_kwargs["splice_needles"] = rkl.codename_splice_needles(pub._gate_insertion_values(params))  # noqa: SLF001
        if "stats" in params_of_codename:
            codename_kwargs["stats"] = codename_stats

    withheld = (
        (lambda rels, _t=target: pub._paths_the_row_allowlist_denies(_t, rels))  # noqa: SLF001
        if getattr(target, "allowlist", "") else None
    )

    started = time.process_time()
    drift = rkl.drifted_in_tree(target.source_dir, transform, cache=cache, params_digest=digest, files=files)
    drift_transformed = snap()[0]
    codename = (
        rkl.codename_hits_in_tree(target.source_dir, transform, withheld, cache=cache, params_digest=digest,
                                  files=files, **codename_kwargs)
        if args.row.startswith("agent-klabauter") else []
    )
    process_ms = (time.process_time() - started) * 1000.0
    transformed, memo_hits = snap()
    prefiltered = codename_stats.get("prefiltered", 0)

    line = (f"files={len(files)} transformed={transformed} memo_hits={memo_hits} "
            f"prefiltered={prefiltered} process_ms={process_ms:.0f}")
    print(line)
    print(f"drift_hits={len(drift)} codename_hits={len(codename)} drift_transformed={drift_transformed} "
          f"codename_transformed={transformed - drift_transformed} cold_identity={args.cold_identity} base={args.base}")

    from coordinator_core import run_scratch

    out_dir = run_scratch.scratch_root() / "bench-repo-key-gate"
    try:
        run_scratch.ensure_root_entry(out_dir, "bench-repo-key-gate")
        (out_dir / f"{args.row}.json").write_text(json.dumps({
            "line": line, "drift_hits": sorted(map(list, drift)), "codename_hits": sorted(map(list, codename)),
        }, indent=1, default=str), encoding="utf-8")
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
