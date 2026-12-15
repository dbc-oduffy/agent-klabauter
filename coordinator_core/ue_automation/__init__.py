"""UE headless automation contract consumed by the host test leg."""

from coordinator_core.ue_automation.headless_contract import (
    HEADLESS_ENTRY_KEY,
    STATUS_FAIL,
    STATUS_INFRA,
    STATUS_PASS,
    UeHeadlessEntryUnset,
    UeTarget,
    build_headless_argv,
    has_nullrhi,
    is_automation_launch,
    parse_report,
    parse_ue_target,
    render_reason,
    resolve_entry_point,
)

__all__ = [
    "HEADLESS_ENTRY_KEY",
    "STATUS_FAIL",
    "STATUS_INFRA",
    "STATUS_PASS",
    "UeHeadlessEntryUnset",
    "UeTarget",
    "build_headless_argv",
    "has_nullrhi",
    "is_automation_launch",
    "parse_report",
    "parse_ue_target",
    "render_reason",
    "resolve_entry_point",
]
