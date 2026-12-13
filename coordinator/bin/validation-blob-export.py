#!/usr/bin/env python3
"""validation-blob-export -- write named git blobs plus a provenance receipt to one tar artifact.

Direct-import trampoline over coordinator_core.testing.validation_blob_export.main:

  validation-blob-export [--repo <repo>] --commit <rev> --blob <hash> [--blob <hash>]...
      --out <file.tar> [--attribution <file.json>] [--diff-digest <hex>]

Exit status: 0 exported, 2 usage, 3 export failed or engine unresolvable.
"""

from __future__ import annotations

import sys
from collections.abc import Callable

USAGE = (
    "usage: validation-blob-export [--repo <repo>] --commit <rev> --blob <hash> [--blob <hash>]... "
    "--out <file.tar> [--attribution <file.json>] [--diff-digest <hex>]"
)


def _load_main() -> Callable[[list[str]], int]:
    import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import _resolve_engine_root

    root = _resolve_engine_root()
    if root not in sys.path:
        sys.path.insert(0, root)
    from coordinator_core.testing import validation_blob_export

    return validation_blob_export.main


def main(argv: list[str]) -> int:
    if any(a in ("-h", "--help") for a in argv):
        print(USAGE)
        return 0
    try:
        engine_main = _load_main()
    except (RuntimeError, ImportError) as exc:
        import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
        from engine_failure import EFFECT_NOT_RUN, message

        print(message("validation-blob-export", exc, effect=EFFECT_NOT_RUN), file=sys.stderr)
        return 3
    return engine_main(argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
