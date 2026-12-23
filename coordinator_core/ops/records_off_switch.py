"""Per-repo off switch for automatic clean-up: `<repo>/.coordinator-local/records-off.json`.

Its presence alone holds the repo; content is not read. Honoured by the hand-off scratch sweep, the
emitted-output prune, `fleet.scratch_hygiene` with apply, and the run-record prune.
"""

from __future__ import annotations

import os

MARKER_PARTS = (".coordinator-local", "records-off.json")


def prune_held(repo_root) -> bool:
    """True when the marker exists in any form, or cannot be looked at."""
    try:
        os.lstat(os.path.join(os.fspath(repo_root), *MARKER_PARTS))
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return True
