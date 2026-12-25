"""Model and effort ordering for dispatch rewrites and the Opus grant check."""

from __future__ import annotations
from typing import Any, Dict, Optional

_MODEL_ORDER: Dict[str, int] = {"haiku": 0, "sonnet": 1, "opus": 2}
_EFFORT_ORDER: Dict[str, int] = {"low": 0, "medium": 1, "high": 2, "xhigh": 3, "max": 4}


def _clean_str(value: Any) -> Optional[str]:
    return value.strip() if isinstance(value, str) and value.strip() else None
