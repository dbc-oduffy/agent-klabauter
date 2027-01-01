"""Fail-closed ask classifier: separates operational coordination asks from code-change asks."""
from __future__ import annotations

import re

from coordinator_core.roadmap.wiring_clause import named_wiring

ASK_CLASS_OPERATIONAL = "operational"
ASK_CLASS_CODE = "code"

OPS_ASK_8FBDEA = (
    "Group EM 305 asks every idle peer EM to report its state. For each idle EM, confirm whether "
    "the warm server is installed, check the installed observations on that box, and relay what "
    "you see back to me so I can collect the observations across EMs."
)

_COORDINATION = re.compile(
    r"\b(?:ask(?:s|ed)?|relay(?:s|ed)?|report(?:s|ed)?|collect(?:s|ed)?|confirm(?:s|ed)?|check(?:s|ed)?)\b",
    re.IGNORECASE,
)
_SCOPE = re.compile(
    r"\b(?:EMs?|peers?|boxes|box)\b",
    re.IGNORECASE,
)
_FILE_EXT = re.compile(
    r"(?<![\w])[\w.\-/\\]*\.(?:py|pyi|mjs|cjs|js|jsx|ts|tsx|ps1|sh|rs|cpp|h|hpp|cs|go|java|json|ya?ml|toml|md)\b",
    re.IGNORECASE,
)
_PATH = re.compile(r"\b[\w\-]+/[\w\-]+(?:/[\w.\-]+)*\.\w+\b")
_INVOKE_OP = re.compile(r"\bcoordinator-invoke\b", re.IGNORECASE)
_MAKE_SIZING = re.compile(r"\bmake\s+(?:the\s+)?sizing\b", re.IGNORECASE)
_CODE_VERB = re.compile(
    r"\b(?:fix|implement|refactor|add|test|build|rewrite|patch)\w*\s+(?:the\s+|a\s+|an\s+|new\s+)?(?:[\w\-]+\s+){0,2}"
    r"(?:function|module|class|op|operation|mechanism|gate|guard|hook|script|classifier|route|router|"
    r"entry\s+point|bug|test|tests|handler|schema|check|cli)\b",
    re.IGNORECASE,
)
_CODE_NOUN = re.compile(
    r"\b(?:expose|dashboard|endpoint|api|ui|persist|store|schema|regression\s+tests?|code\s+change|production\s+code|unit\s+tests?|pull\s+request)\b",
    re.IGNORECASE,
)


_BEHAVIOUR_CHANGE = re.compile(
    r"\b(?:make|change|ensure|should|must|stop|prevent|always|never|automatic(?:ally)?|whenever|from\s+now\s+on)\b",
    re.IGNORECASE,
)


def _code_signal(text: str) -> bool:
    entries, checks = named_wiring(text)
    if entries or checks:
        return True
    return any(
        p.search(text)
        for p in (_FILE_EXT, _PATH, _INVOKE_OP, _MAKE_SIZING, _CODE_VERB, _CODE_NOUN, _BEHAVIOUR_CHANGE)
    )


def classify_ask(intent: str) -> str:
    """ASK_CLASS_OPERATIONAL only for a coordination ask across EMs or installed state with no code-change signal; else ASK_CLASS_CODE."""
    text = " ".join(str(intent or "").split())
    if not text or _code_signal(text):
        return ASK_CLASS_CODE
    if _COORDINATION.search(text) and _SCOPE.search(text):
        return ASK_CLASS_OPERATIONAL
    return ASK_CLASS_CODE
