"""coordinator_core.ops.ceremony.commit_path_legality -- refuses an engine commit
that would land a path Windows cannot check out.

Every path component is checked before the engine lands it. A deletion can
remove an illegal path. The existing override is COORDINATOR_OVERRIDE_ILLEGAL_FILENAME.
"""

from __future__ import annotations

import os
import re
from typing import Mapping, Optional

from coordinator_core.bash_guards._helpers import csn_check

_OVERRIDE_ENV = "COORDINATOR_OVERRIDE_ILLEGAL_FILENAME"


def _safe_suggestion(raw_name: str) -> str:
    illegal = ':?*<>|"\\/'
    translated = "".join("-" if c in illegal else c for c in raw_name)
    squeezed = re.sub(r"-+", "-", translated)
    squeezed = re.sub(r"^-", "", squeezed)
    squeezed = re.sub(r"-$", "", squeezed)
    squeezed = re.sub(r"[. ]*$", "", squeezed)
    return squeezed


def illegal_path_refusal(assembled: Mapping[str, object]) -> Optional[str]:
    if os.environ.get(_OVERRIDE_ENV) == "1":
        return None
    refusals = []
    for path, entry in assembled.items():
        if not (isinstance(entry, tuple) and len(entry) == 2):
            continue
        for component in path.split("/"):
            hint = csn_check(component)
            if hint is not None:
                refusals.append(
                    f"{path}: component '{component}' carries a {hint!r}, which breaks "
                    f"Windows checkout. Use instead: `{_safe_suggestion(component)}`."
                )
                break
    return "\n".join(refusals) if refusals else None
